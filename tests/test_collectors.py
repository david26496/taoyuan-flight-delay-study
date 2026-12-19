"""Offline failure/boundary tests: no real credentials or research snapshots."""
import contextlib
import gzip
from datetime import datetime, timedelta
import hashlib
import http.client
import io
import json
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from unittest.mock import patch, Mock
import urllib.error

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import collection_common as common
import collect_flightforecast as forecast
import collect_taoyuan as taoyuan
import collect_tdx as tdx

AT = common.START + timedelta(minutes=17)
FEED = b"1,A,CI,\xa4\xa4\xb5\xd8,0001,A1,2026/09/17,00:00,2026/09/17,00:05,NRT,Narita,\xa4\xe9,ARRIVED,B777,,,,01,\r\n"
ROW = {"FlightDate": "2026-09-17", "FlightNumber": "123", "AirlineID": "CI",
       "DepartureAirportID": "NRT", "ArrivalAirportID": "TPE", "UpdateTime": "2026-09-17T00:10:00+08:00",
       "ActualArrivalTime": None, "CodeShare": "XX999", "future_field": "preserve me"}


def response(body=FEED, status=200, headers=None):
    result = Mock(status=status, headers=headers or {"Content-Type": "text/plain"})
    result.read.return_value = body
    result.__enter__ = Mock(return_value=result)
    result.__exit__ = Mock(return_value=False)
    return result


def http_error(status):
    return urllib.error.HTTPError(taoyuan.SOURCE_URL, status, 'error', {}, io.BytesIO(b'error'))


def forecast_index(initial_date, update_date):
    prefix = 'https://www.taoyuan-airport.com/uploads/fos/'
    return json.dumps({
        'original': [{'path': f'{prefix}{initial_date}.xls', 'extname': 'xls'}],
        'updates': [{'path': f'{prefix}{update_date}_update.xls', 'extname': 'xls'}],
    }).encode()


class CollectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)
        patch("collection_common.ROOT", self.root).start()
        self.clock = patch("collection_common.now", return_value=AT).start()
        self.addCleanup(patch.stopall)
        patch("collection_common.time.sleep").start()
        self.output = io.StringIO()
        redirect = contextlib.redirect_stdout(self.output); redirect.__enter__()
        self.addCleanup(redirect.__exit__, None, None, None)

    def records(self):
        return [json.loads(p.read_text()) for p in self.root.glob("logs/*/*.json")]

    def test_window_boundaries(self):
        for at, expected in [(common.START-timedelta(microseconds=1), False), (common.START, True),
                             (common.RESEARCH_END, True), (common.END, True),
                             (common.END+timedelta(microseconds=1), False),
                             (datetime(2027,9,17,tzinfo=common.TZ), False)]:
            with self.subTest(at=at): self.assertEqual(common.in_window(at), expected)
        with self.assertRaises(ValueError):common.in_window(datetime(2026,9,17))

    def test_outside_window_does_not_touch_disk_or_network(self):
        self.clock.return_value = common.START-timedelta(seconds=1)
        with patch.object(common.OPENER,"open") as network:
            self.assertEqual(common.run_collector("tdx",tdx.collect),0)
        network.assert_not_called()
        self.assertEqual(list(self.root.iterdir()),[])

    def test_success_preserves_big5_crlf_and_hash(self):
        with patch.object(common.OPENER,"open",return_value=response()):
            self.assertEqual(common.run_collector("taoyuan",taoyuan.collect),0)
        p=self.root/f"raw/taoyuan/a_flight_{AT:%Y%m%d_%H%M%S}.txt.gz"
        self.assertEqual(gzip.decompress(p.read_bytes()), FEED)
        saved=next(r for r in self.records() if r['event']=='snapshot_saved')
        self.assertEqual(saved['sha256'],hashlib.sha256(p.read_bytes()).hexdigest())
        self.assertEqual(saved['source_sha256'],hashlib.sha256(FEED).hexdigest())
        self.assertEqual(saved['stored_size'],len(p.read_bytes()))
        self.assertEqual(saved['response_size'],len(FEED))
        self.assertEqual(saved['http_status'],200)

    def test_html_even_with_http_200_is_not_saved(self):
        for body,headers in [(b'<html>error</html>',{}),(b'\xff\xfe<\x00h\x00t\x00m\x00l\x00>',{}),
                             (FEED,{'content-type':'text/html'}),(b'',{}),(b'not a feed',{})]:
            with self.subTest(body=body), self.assertRaises(common.CollectionError):taoyuan.validate(body,headers)
        with patch.object(common.OPENER,"open",return_value=response(b'<html>Oops</html>')):
            self.assertEqual(common.run_collector("taoyuan",taoyuan.collect),1)
        self.assertFalse((self.root/'raw').exists())

    def test_no_overwrite_even_on_collision(self):
        p=self.root/f'raw/taoyuan/a_flight_{AT:%Y%m%d_%H%M%S}.txt'
        common.atomic_new(p,b'original')
        with self.assertRaises(common.CollectionError):common.save_snapshot('taoyuan','a_flight','txt',FEED)
        self.assertEqual(p.read_bytes(),b'original')
        self.assertEqual(list(p.parent.glob('*.tmp')),[])

    def test_retry_backoff_and_timeout(self):
        errors=[urllib.error.HTTPError(taoyuan.SOURCE_URL,503,'Unavailable',{},io.BytesIO(b'error')) for _ in range(2)]
        with patch.object(common.OPENER,'open',side_effect=[*errors,response()]) as network:
            body,_=common.request_bytes(taoyuan.SOURCE_URL,common.RunLog('taoyuan'))
        self.assertEqual(body,FEED)
        self.assertEqual(network.call_count,3)
        self.assertEqual(network.call_args.kwargs['timeout'],30)
        self.assertEqual([x.args[0] for x in common.time.sleep.call_args_list],[2,4])

    def test_retry_exhaustion_and_unauthorized(self):
        for status,attempts in [(503,4),(429,4),(401,1),(404,1)]:
            with self.subTest(status=status):
                def fail(*args,**kwargs):raise urllib.error.HTTPError(taoyuan.SOURCE_URL,status,'error',{},io.BytesIO(b'failed'))
                with patch.object(common.OPENER,'open',side_effect=fail) as network:
                    self.assertEqual(common.run_collector('taoyuan',taoyuan.collect),1)
                self.assertEqual(network.call_count,attempts)
        self.assertFalse((self.root/'raw').exists())

    def test_incomplete_read_is_retried(self):
        incomplete=response();incomplete.read.side_effect=http.client.IncompleteRead(b'partial',100)
        with patch.object(common.OPENER,'open',side_effect=[incomplete,response()]) as network:
            common.request_bytes(taoyuan.SOURCE_URL,common.RunLog('taoyuan'))
        self.assertEqual(network.call_count,2)

    def test_empty_response_is_retried_and_recovers(self):
        with patch.object(common.OPENER,'open',side_effect=[response(b''),response()]) as network:
            self.assertEqual(common.run_collector('taoyuan',taoyuan.collect),0)
        self.assertEqual(network.call_count,2)
        p=self.root/f'raw/taoyuan/a_flight_{AT:%Y%m%d_%H%M%S}.txt.gz'
        self.assertEqual(gzip.decompress(p.read_bytes()),FEED)
        attempts=sorted((r for r in self.records() if r['event']=='http_attempt'),key=lambda r:r['attempt'])
        self.assertEqual([(a['attempt'],a['error']) for a in attempts],[(1,'empty HTTP response'),(2,None)])

    def run_flight_recovery_cli(self, responses, *, oversleep=0, minute=12):
        start = AT.replace(minute=minute)
        self.clock.return_value = start
        waits = []

        def sleep(seconds):
            if seconds >= 60:
                waits.append(seconds)
            self.clock.return_value += timedelta(seconds=seconds + (oversleep if seconds >= 60 else 0))

        with patch.object(common.time, 'sleep', side_effect=sleep), \
             patch.object(common.OPENER, 'open', side_effect=responses) as network, \
             patch.object(sys, 'argv', [taoyuan.__file__, '--recover-empty']), \
             self.assertRaises(SystemExit) as exit:
            runpy.run_path(taoyuan.__file__, run_name='__main__')
        return exit.exception.code, network.call_count, waits

    def test_hourly_recovery_waits_until_30_then_stops_after_success(self):
        rc, attempts, waits = self.run_flight_recovery_cli([response(b'')] * 4 + [response()])
        self.assertEqual((rc, attempts, waits), (0, 5, [18 * 60 - 14]))
        files = list(self.root.glob('raw/taoyuan/*.txt.gz'))
        self.assertEqual(len(files), 1)
        self.assertTrue(files[0].name.endswith('3000.txt.gz'))
        self.assertEqual(gzip.decompress(files[0].read_bytes()), FEED)
        self.assertEqual(sum(r['event'] == 'collection_complete' for r in self.records()), 1)

    def test_hourly_recovery_covers_second_slot_and_preserves_final_failure(self):
        rc, attempts, waits = self.run_flight_recovery_cli([response(b'')] * 12)
        self.assertEqual((rc, attempts, waits), (1, 12, [18 * 60 - 14, 15 * 60 - 14]))
        self.assertFalse(list(self.root.glob('raw/taoyuan/*.txt.gz')))
        records = self.records()
        self.assertEqual(sum(r['event'] == 'flight_recovery_attempt' for r in records), 2)
        self.assertEqual(sum(r['event'] == 'collection_failed' for r in records), 1)

    def test_hourly_recovery_saves_real_time_at_45(self):
        rc, attempts, waits = self.run_flight_recovery_cli([response(b'')] * 8 + [response()])
        self.assertEqual((rc, attempts, waits), (0, 9, [18 * 60 - 14, 15 * 60 - 14]))
        files = list(self.root.glob('raw/taoyuan/*.txt.gz'))
        self.assertEqual(len(files), 1)
        self.assertTrue(files[0].name.endswith('4500.txt.gz'))

    def test_hourly_recovery_skips_past_slots_and_never_fetches_in_next_hour(self):
        rc, attempts, waits = self.run_flight_recovery_cli([response(b'')] * 4, oversleep=16 * 60, minute=31)
        self.assertEqual((rc, attempts, waits), (1, 4, [14 * 60 - 14]))
        self.assertFalse(list(self.root.glob('raw/taoyuan/*.txt.gz')))
        self.assertFalse(any(r['event'] == 'flight_recovery_attempt' for r in self.records()))

    def test_hourly_recovery_does_not_wait_for_nonempty_or_malformed_data(self):
        self.assertEqual(self.run_flight_recovery_cli([response()]), (0, 1, []))
        self.assertEqual(self.run_flight_recovery_cli([response(b'<html>error</html>')] * 4), (1, 4, []))

    def test_520_recovers_at_30_and_preserves_original_bytes(self):
        self.assertEqual(self.run_flight_recovery_cli([http_error(520), response()]),
                         (0, 2, [18 * 60]))
        files = list(self.root.glob('raw/taoyuan/*.txt.gz'))
        self.assertEqual(len(files), 1)
        self.assertTrue(files[0].name.endswith('3000.txt.gz'))
        self.assertEqual(gzip.decompress(files[0].read_bytes()), FEED)

    def test_520_then_empty_recovers_at_45(self):
        responses = [http_error(520)] + [response(b'')] * 4 + [response()]
        self.assertEqual(self.run_flight_recovery_cli(responses),
                         (0, 6, [18 * 60, 15 * 60 - 14]))
        self.assertEqual(len(list(self.root.glob('raw/taoyuan/*4500.txt.gz'))), 1)

    def test_520_exhausts_both_slots_without_writing_snapshot(self):
        self.assertEqual(self.run_flight_recovery_cli([http_error(520) for _ in range(3)]),
                         (1, 3, [18 * 60, 15 * 60]))
        self.assertFalse(list(self.root.glob('raw/taoyuan/*.txt.gz')))
        self.assertEqual(sum(r['event'] == 'collection_failed' for r in self.records()), 1)

    def test_520_wait_does_not_fetch_in_the_next_hour(self):
        self.assertEqual(self.run_flight_recovery_cli([http_error(520)], oversleep=16 * 60, minute=31),
                         (1, 1, [14 * 60]))
        self.assertFalse(list(self.root.glob('raw/taoyuan/*.txt.gz')))

    def test_permanent_or_other_http_errors_do_not_wait_for_hourly_recovery(self):
        self.assertEqual(self.run_flight_recovery_cli([http_error(404)]), (1, 1, []))
        self.assertEqual(self.run_flight_recovery_cli([http_error(503) for _ in range(4)]), (1, 4, []))

    def test_snapshot_collision_cannot_spill_into_next_hour(self):
        at = AT.replace(minute=59, second=59)
        self.clock.return_value = at
        existing = self.root / f'raw/taoyuan/a_flight_{at:%Y%m%d_%H%M%S}.txt.gz'
        common.atomic_new(existing, b'original')
        with patch.object(common.time, 'sleep', side_effect=lambda _: setattr(
                self.clock, 'return_value', at + timedelta(seconds=2))):
            with self.assertRaisesRegex(common.CollectionError, 'expired before save'):
                common.save_snapshot('taoyuan', 'a_flight', 'txt.gz', FEED,
                                     enforce_window=False, required_hour=at.replace(minute=0, second=0))
        self.assertEqual(list(existing.parent.iterdir()), [existing])
        self.assertEqual(existing.read_bytes(), b'original')

    def test_content_length_mismatch_and_compression(self):
        with patch.object(common.OPENER,'open',return_value=response(headers={'Content-Length':'999'})) as network:
            with self.assertRaises(common.CollectionError):common.request_bytes(taoyuan.SOURCE_URL,common.RunLog('taoyuan'))
        self.assertEqual(network.call_count,4)
        with patch.object(common.OPENER,'open',return_value=response(headers={'Content-Encoding':'gzip'})):
            with self.assertRaises(common.CollectionError):common.request_bytes(taoyuan.SOURCE_URL,common.RunLog('taoyuan'))

    def test_taoyuan_entry_point_saves_after_former_study_deadline(self):
        at = datetime(2027, 1, 1, tzinfo=common.TZ)
        self.clock.return_value = at
        old_snapshot = self.root / 'raw/taoyuan/a_flight_20261106_000700.txt'
        common.atomic_new(old_snapshot, FEED)
        with patch.object(common.OPENER, 'open', return_value=response()), patch.object(sys, 'argv', [taoyuan.__file__]), self.assertRaises(SystemExit) as exit:
            runpy.run_path(taoyuan.__file__, run_name='__main__')
        self.assertEqual(exit.exception.code, 0)
        fresh_snapshot = old_snapshot.with_name(f'a_flight_{at:%Y%m%d_%H%M%S}.txt.gz')
        self.assertEqual(gzip.decompress(fresh_snapshot.read_bytes()), FEED)
        self.assertEqual(old_snapshot.read_bytes(), FEED)

    def test_forecast_download_and_archive_after_former_study_deadline(self):
        at = datetime(2027, 1, 1, tzinfo=common.TZ)
        self.clock.return_value = at
        item = {'url': 'https://www.taoyuan-airport.com/uploads/fos/2027_01_01.xls',
                'date': '2027-01-01', 'variant': 'initial', 'format': 'xls'}
        index, report = b'{"mock":"index"}', b'forecast workbook bytes'
        with (patch.object(forecast, 'now', return_value=at),
              patch.object(forecast, 'links', return_value=[item]),
              patch.object(forecast, 'validate', return_value={}),
              patch.object(common.OPENER, 'open', side_effect=[response(index), response(report)])):
            self.assertEqual(forecast.main(['--output-root', str(self.root)]), 0)
        report_dir = self.root / 'raw/taoyuan_forecast/2027-01-01/initial'
        self.assertEqual([p.read_bytes() for p in report_dir.iterdir()], [report])
        audit = next((self.root / 'logs/taoyuan_forecast').glob('*.json'))
        self.assertTrue(json.loads(audit.read_text())['success'])

    def run_forecast_index(self, body):
        at = datetime(2026, 12, 17, 12, 12, tzinfo=common.TZ)
        self.clock.return_value = at
        with (patch.object(forecast, 'now', return_value=at),
              patch.object(forecast, 'validate', return_value={}),
              patch.dict('os.environ', {'GITHUB_ACTIONS': 'true'}),
              patch.object(common.OPENER, 'open', side_effect=lambda req, **_: response(
                  body if req.full_url == forecast.INDEX else b'forecast workbook'))):
            self.assertEqual(forecast.main(['--output-root', str(self.root)]), 0)
        return sorted(self.records(), key=lambda r: r['run_id'])

    def test_forecast_stale_200_index_has_auditable_warning_and_keeps_raw(self):
        body = forecast_index('2026_12_11', '2026_12_10')
        audit, = self.run_forecast_index(body)
        self.assertTrue(audit['success'])
        self.assertEqual(audit['warnings'], [{'code': 'stale_forecast_index',
            'expected_date': '2026-12-17', 'latest_listed_date': '2026-12-11'}])
        self.assertTrue(any(e['event'] == 'stale_forecast_index' for e in audit['requests']))
        self.assertIn('::warning title=Stale Taoyuan forecast index::', self.output.getvalue())
        self.assertEqual(next((self.root / forecast.RAW / 'index').glob('*.json')).read_bytes(), body)

    def test_forecast_warns_if_current_day_disappears_even_when_tomorrow_is_listed(self):
        today = self.root / forecast.RAW / '2026-12-17' / 'initial' / 'verified.ods'
        common.atomic_new(today, b'previously verified')
        audit, = self.run_forecast_index(forecast_index('2026_12_18', '2026_12_16'))
        self.assertEqual(audit['warnings'][0]['code'], 'stale_forecast_index')
        self.assertEqual(today.read_bytes(), b'previously verified')

    def test_forecast_unchanged_index_for_today_does_not_warn(self):
        body = forecast_index('2026_12_17', '2026_12_17')
        self.run_forecast_index(body)
        audits = self.run_forecast_index(body)
        self.assertEqual(len(audits), 2)
        self.assertTrue(all(a['warnings'] == [] for a in audits))
        self.assertNotIn('::warning', self.output.getvalue())
        self.assertEqual(sorted(a['saved'] for a in audits), [0, 4])

    def test_tdx_missing_secrets_fails_without_network(self):
        with patch.dict('os.environ',{},clear=True),patch.object(common.OPENER,'open') as network:
            self.assertEqual(common.run_collector('tdx',tdx.collect),1)
        network.assert_not_called()
        self.assertFalse((self.root/'raw').exists())

    def test_token_is_never_logged(self):
        secret='test-only-secret';token='test-only-bearer'
        with patch.dict('os.environ',{'TDX_CLIENT_ID':'test-id','TDX_CLIENT_SECRET':secret}),patch.object(common.OPENER,'open',return_value=response(json.dumps({'access_token':token,'token_type':'Bearer'}).encode())):
            self.assertEqual(tdx.access_token(common.RunLog('tdx')),token)
        all_logs=''.join(p.read_text() for p in self.root.glob('logs/*/*.json'))+self.output.getvalue()
        self.assertNotIn(secret,all_logs);self.assertNotIn(token,all_logs)
        self.assertIsNone(self.records()[0]['sha256'])

    def test_bad_token_response_does_not_leak_body(self):
        with patch.dict('os.environ',{'TDX_CLIENT_ID':'test-id','TDX_CLIENT_SECRET':'secret'}),patch.object(common.OPENER,'open',return_value=response(b'{"error":"sensitive-value"}')):
            self.assertEqual(common.run_collector('tdx',tdx.collect),1)
        self.assertNotIn('sensitive-value',self.output.getvalue())

    def test_oauth_failure_logs_only_allowlisted_protocol_code(self):
        for code,expected in [('invalid_client','invalid_client'),('sensitive-value',None)]:
            error=urllib.error.HTTPError(tdx.TOKEN_URL,400,'Bad Request',{},
                io.BytesIO(json.dumps({'error':code,'error_description':'sensitive-value'}).encode()))
            with patch.object(common.OPENER,'open',side_effect=error):
                with self.assertRaises(common.CollectionError):
                    common.request_bytes(tdx.TOKEN_URL,common.RunLog('tdx'),sensitive=True)
            record=json.loads(self.output.getvalue().splitlines()[-1])
            self.assertEqual(record['oauth_error'],expected)
            self.assertNotIn('sensitive-value',self.output.getvalue())

    def test_tdx_pages_are_original_bytes_and_terminate_on_empty(self):
        raw=b' [\n'+json.dumps(ROW,ensure_ascii=False).encode()+b'\n] \r\n'
        calls=[]
        def save(source,prefix,ext,body):
            calls.append(body);return f'raw/tdx/page{len(calls)}.json',AT.isoformat()
        with patch.object(tdx,'access_token',return_value='test-token'),patch.object(tdx,'request_bytes',side_effect=[(raw,{}),(b' []\r\n',{})]) as network,patch.object(tdx,'save_snapshot',side_effect=save):
            self.assertEqual(common.run_collector('tdx',tdx.collect),0)
        self.assertEqual(calls,[raw,b' []\r\n'])
        self.assertIn('%24skip=1',network.call_args_list[1].args[0])
        self.assertEqual(network.call_count,2)
        self.assertTrue(any(r['event']=='collection_complete' for r in self.records()))

    def test_tdx_repeated_pages_fail_boundedly(self):
        raw=json.dumps([ROW]).encode()
        with patch.object(tdx,'access_token',return_value='test-token'),patch.object(tdx,'request_bytes',return_value=(raw,{})) as network:
            self.assertEqual(common.run_collector('tdx',tdx.collect),1)
        self.assertEqual(network.call_count,2)
        self.assertEqual(len(list(self.root.glob('raw/tdx/*.json'))),1)

    def test_tdx_nulls_and_unknown_fields_are_allowed(self):
        raw=json.dumps([ROW]).encode()
        self.assertEqual(tdx.validate(raw,{}),[ROW])
        for body in [b'{"error":"oops"}',b'null',b'[123]',b'[{"FlightNumber":"1"}]',b'invalid']:
            with self.subTest(body=body),self.assertRaises(common.CollectionError):tdx.validate(body,{})

    def test_redirects_are_not_followed(self):
        self.assertIsNone(common.NoRedirect().redirect_request(None,None,302,'',{},'https://example.com'))

    def test_window_closing_prevents_raw_write(self):
        self.clock.return_value=common.END+timedelta(seconds=1)
        with self.assertRaises(common.WindowClosed):common.save_snapshot('taoyuan','a_flight','txt',FEED)
        self.assertFalse((self.root/'raw').exists())

    def test_partial_collection_at_window_end_is_failure(self):
        def partial(log):
            log.snapshots.append('raw/tdx/existing-page.json')
            raise common.WindowClosed()
        self.assertEqual(common.run_collector('tdx',partial),1)

    def test_network_timeout_exhausts_retries(self):
        with patch.object(common.OPENER,'open',side_effect=TimeoutError()) as network:
            self.assertEqual(common.run_collector('taoyuan',taoyuan.collect),1)
        self.assertEqual(network.call_count,4)
        self.assertFalse((self.root/'raw').exists())


if __name__=='__main__':unittest.main()
