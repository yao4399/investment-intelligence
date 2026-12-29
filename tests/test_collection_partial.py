import datetime as dt
import hashlib
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

import pandas as pd
import requests

from index_valuation import collectors
from index_valuation.collection_reliability import (checkpoint, collect_group, classify_error,
    CollectionUnavailable, MissingData)
from index_valuation.market_calendar import session_context
from index_valuation.signals import _market_collection_issues
from scripts import update_index_valuation_daily as updater
from tests.test_index_valuation_shell_runtime import publish_report

DAY = '2026-10-08'


def rows(identity='US_DJI', day=DAY):
    return pd.DataFrame({'trade_date': pd.to_datetime([day]), 'index_id': [identity],
        'market': ['US'], 'close': [100.], 'total_return_close': [101.]})


def yahoo_response(day=DAY, adjusted=True, timezone='America/New_York'):
    r = mock.Mock()
    timestamp = int(pd.Timestamp(day + ' 16:00', tz=timezone).timestamp())
    indicators = {'quote': [{'close': [100.]}]}
    if adjusted:
        indicators['adjclose'] = [{'adjclose': [101.]}]
    r.json.return_value = {'chart': {'result': [{'timestamp': [timestamp],
        'meta': {'exchangeTimezoneName': timezone}, 'indicators': indicators}]}}
    return r


class CollectionPartialTests(unittest.TestCase):
    def test_primary_lag_uses_same_provider_alias(self):
        with mock.patch.object(collectors.requests, 'get', side_effect=[yahoo_response('2026-10-07'), yahoo_response()]) as get:
            frame = collectors._yahoo_chart('DIA', pd.Timestamp('2026-10-01'), pd.Timestamp(DAY), expected_date=DAY, adjusted_required=True)
        self.assertEqual(frame.iloc[-1]['trade_date'].strftime('%Y-%m-%d'), DAY)
        self.assertIn('query2', get.call_args.args[0])
        self.assertEqual(get.call_count, 2)

    def test_both_transports_stale_rejected(self):
        with mock.patch.object(collectors.requests, 'get', return_value=yahoo_response('2026-10-07')) as get:
            with self.assertRaises(MissingData) as raised:
                collectors._yahoo_chart('DIA', pd.Timestamp('2026-10-01'), pd.Timestamp(DAY), expected_date=DAY)
        self.assertEqual(raised.exception.category, 'provider_lag')
        self.assertEqual(get.call_count, 3)

    def test_missing_adjustment_never_becomes_raw_price_return(self):
        with mock.patch.object(collectors.requests, 'get', return_value=yahoo_response(adjusted=False)):
            with self.assertRaises(MissingData):
                collectors._yahoo_chart('DIA', pd.Timestamp('2026-10-01'), pd.Timestamp(DAY), adjusted_required=True)

    def test_exchange_timezone_preserves_tokyo_session_not_utc_previous_date(self):
        response = yahoo_response(timezone='Asia/Tokyo')
        response.json.return_value['chart']['result'][0]['timestamp'] = [int(pd.Timestamp(DAY + ' 00:30', tz='Asia/Tokyo').timestamp())]
        with mock.patch.object(collectors.requests, 'get', return_value=response):
            frame = collectors._yahoo_chart('TEST', pd.Timestamp('2026-10-01'), pd.Timestamp(DAY), expected_date=DAY)
        self.assertEqual(str(frame.iloc[0]['trade_date'].date()), DAY)

    def test_network_dns_then_alias_recovers(self):
        with mock.patch.object(collectors.requests, 'get', side_effect=[requests.ConnectionError('Failed to resolve host'), yahoo_response()]):
            self.assertEqual(len(collectors._yahoo_chart('DIA', pd.Timestamp('2026-10-01'), pd.Timestamp(DAY))), 1)
        self.assertEqual(classify_error(requests.ConnectionError('Failed to resolve host'))['category'], 'network_dns')

    def test_provider_empty_and_html_schema_change_are_distinct(self):
        for html, category in [('暂无收盘价、PE、PB、股息率均完整的同日数据', 'provider_missing'),
                               ('<html>renamed data scripts</html>', 'provider_schema')]:
            response = mock.Mock(text=html)
            with mock.patch.object(collectors.requests, 'get', return_value=response):
                with self.assertRaises(MissingData) as raised:
                    collectors._etfrun_index_payload('000929', 'SSE')
            self.assertEqual(raised.exception.category, category)

    def test_one_index_missing_does_not_discard_others(self):
        def worker(identity):
            if identity == 'US_DJI':
                raise MissingData('未提供道指数据')
            return rows(identity)
        frame = collect_group('US', list(collectors.US_INDICES), worker, lambda x:x, lambda x:x, DAY)
        self.assertEqual(set(frame['index_id']), {'US_SP500', 'US_NDX'})
        self.assertEqual(frame.attrs['collection_diagnostics']['errors'][0]['category'], 'provider_missing')

    def test_bad_completed_date_does_not_stamp_as_live(self):
        stamp = mock.Mock(side_effect=lambda x:x)
        with self.assertRaises(CollectionUnavailable):
            collect_group('US', ['US_DJI'], lambda _:rows(day='2026-10-07'), lambda x:x, stamp, DAY)
        stamp.assert_not_called()

    def test_official_fallback_only_requests_missing_index(self):
        frame = rows('CSI_000928');frame['market'] = 'CN'
        frame.attrs['collection_diagnostics'] = {'errors': [{'index_id':'CSI_000929', 'category':'provider_missing'}]}
        alt = rows('CSI_EW_000929');alt['market'] = 'CN';alt.attrs['collection_diagnostics'] = {'errors':[]}
        with mock.patch.object(collectors, 'collect_csi_sectors', return_value=frame), mock.patch.object(collectors, 'collect_csi_sectors_etfrun', return_value=alt) as fallback:
            result = collectors.collect_csi_sectors_with_fallback(completed_through=DAY)
        self.assertEqual(fallback.call_args.args[2], ['CSI_000929'])
        self.assertEqual(set(result['index_id']), {'CSI_000928','CSI_EW_000929'})

    def test_empty_alternate_does_not_hide_transient_primary_outage(self):
        primary = dict(classify_error(requests.ConnectionError('Failed to resolve host')), index_id='CSI_000929')
        fallback = dict(classify_error(MissingData('暂无完整数据')), index_id='CSI_000929')
        with mock.patch.object(collectors, 'collect_csi_sectors', side_effect=CollectionUnavailable({'errors':[primary]})), mock.patch.object(collectors, 'collect_csi_sectors_etfrun', side_effect=CollectionUnavailable({'errors':[fallback]})):
            with self.assertRaises(CollectionUnavailable) as raised:
                collectors.collect_csi_sectors_with_fallback(index_ids=['CSI_000929'])
        error = raised.exception.diagnostics['errors'][0]
        self.assertTrue(error['retryable'])
        self.assertEqual(error['source_errors']['csi']['category'], 'network_dns')
        self.assertEqual(error['source_errors']['etfrun']['category'], 'provider_missing')

    def test_checkpoint_rejects_hash_old_batch_and_stale_day(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = {'INDEX_VALUATION_BATCH_DIR':tmp, 'INDEX_VALUATION_BATCH_ID':'batch'}
            with mock.patch.dict(os.environ, env):
                checkpoint('US','US_DJI',frame=rows())
            self.assertEqual(len(updater._read_batch(root,'batch','US',DAY)[0]),1)
            self.assertFalse(updater._read_batch(root,'old','US',DAY)[0])
            self.assertFalse(updater._read_batch(root,'batch','US','2026-10-09')[0])
            (root/'US_DJI.csv').write_text('corrupted')
            self.assertFalse(updater._read_batch(root,'batch','US',DAY)[0])

    def test_timeout_salvages_success_retries_only_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp);calls=[]
            def run(command, **kwargs):
                calls.append(command)
                if 'collect' in command:
                    ids = [command[i+1] for i,v in enumerate(command) if v == '--only-index']
                    with mock.patch.dict(os.environ,kwargs['env']):
                        for identity in ids:
                            if identity != 'US_NDX':
                                checkpoint('US',identity,frame=rows(identity))
                            else:
                                checkpoint('US',identity,error=classify_error(MissingData('未提供纳指历史')))
                    raise subprocess.TimeoutExpired(command, 30)
                publish_report(command,root,DAY)
                return subprocess.CompletedProcess(command,0,'{}','')
            with mock.patch.object(updater.subprocess,'run',side_effect=run):
                result=updater._collect_market(python_bin='python',runtime=root,market='US',years=2,
                    attempts=3,timeout_seconds=30,retry_delays=(0,),required_trade_date=DAY)
            self.assertEqual(result['status'],'partial_updated')
            self.assertEqual(result['success_count'],2)
            self.assertEqual(len([x for x in calls if 'collect' in x]),1)
            self.assertNotIn('US_NDX',result['included_index_ids'])

    def test_transient_failure_retries_missing_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);calls=[]
            def run(command,**kwargs):
                if 'collect' in command:
                    ids=[command[i+1] for i,v in enumerate(command) if v=='--only-index'];calls.append(ids)
                    with mock.patch.dict(os.environ,kwargs['env']):
                        for identity in ids:
                            if identity=='US_DJI' and len(calls)==1:
                                checkpoint('US',identity,error=classify_error(requests.ReadTimeout('timeout')))
                            else:
                                checkpoint('US',identity,frame=rows(identity))
                else:
                    publish_report(command,root,DAY)
                return subprocess.CompletedProcess(command,0,'{}','')
            with mock.patch.object(updater.subprocess,'run',side_effect=run):
                result=updater._collect_market(python_bin='python',runtime=root,market='US',years=2,
                    attempts=3,timeout_seconds=30,retry_delays=(0,),required_trade_date=DAY)
            self.assertEqual(calls[1],['US_DJI'])
            self.assertEqual(result['status'],'updated')

    def test_program_exception_is_distinct_and_not_retried(self):
        with tempfile.TemporaryDirectory() as tmp:
            failed=subprocess.CompletedProcess(['collect'],1,'','Traceback: RuntimeError unexpected implementation bug')
            with mock.patch.object(updater.subprocess,'run',return_value=failed) as run:
                result=updater._collect_market(python_bin='python',runtime=Path(tmp),market='US',years=2,
                    attempts=3,timeout_seconds=30,retry_delays=(0,),required_trade_date=DAY)
            self.assertEqual(run.call_count,1)
            self.assertEqual(result['index_errors']['US_DJI']['category'],'program_error')

    def test_calculation_exception_does_not_claim_missing_quotes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            def run(command,**kwargs):
                if 'collect' in command:
                    with mock.patch.dict(os.environ,kwargs['env']):
                        for identity in collectors.US_INDICES:
                            checkpoint('US',identity,frame=rows(identity))
                    return subprocess.CompletedProcess(command,0,'{}','')
                return subprocess.CompletedProcess(command,1,'','calculation crash')
            with mock.patch.object(updater.subprocess,'run',side_effect=run):
                result=updater._collect_market(python_bin='python',runtime=root,market='US',years=2,
                    attempts=3,timeout_seconds=30,retry_delays=(0,),required_trade_date=DAY)
            self.assertEqual(result['status'],'calculation_failed')
            self.assertEqual(result['success_count'],3)
            self.assertEqual(result['stage'],'calculation')

    def test_partial_gate_accepts_only_successful_exact_report_ids(self):
        report={'metadata':{'market':'US','report_date':DAY},'sectors':[{'index_id':'US_SP500'}]}
        statuses={'US':{'status':'partial_updated','trade_date':DAY,'included_index_ids':['US_SP500']}}
        self.assertEqual(_market_collection_issues(report,'MORNING',statuses),[])
        report['sectors'].append({'index_id':'US_DJI'})
        self.assertTrue(_market_collection_issues(report,'MORNING',statuses))

    def test_eastmoney_request_has_original_public_contract_and_hfq(self):
        response = mock.Mock()
        response.json.return_value = {'data': {'klines': ['2026-10-08,1,3.053,4,1,10,20,1,0,0,1']}}
        with mock.patch.object(collectors.requests, 'get', return_value=response) as get:
            result = collectors._eastmoney_etf_hfq('159915', '20241001', '20261008')
        request = get.call_args.kwargs
        self.assertEqual(request['params']['secid'], '0.159915')
        self.assertEqual(request['params']['fqt'], '2')
        self.assertIn('ut', request['params'])
        self.assertIn('Referer', request['headers'])
        self.assertEqual(request['timeout'], (4, 10))
        self.assertAlmostEqual(result.iloc[0]['total_return_close'], 3.053)

    def test_failure_email_subject_and_body_distinguish_parser_from_missing(self):
        from scripts.send_index_valuation_email import _failure_draft
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            reports = root / 'index_valuation_runtime/reports/index_valuation'; reports.mkdir(parents=True)
            args = type('Args', (), {'log':str(root/'logs/update.log'), 'slot':'morning', 'calendar_date': '2026-10-09', 'exit_code':1})()
            for category, expected in [('provider_missing','数据暂未获取'), ('provider_schema','数据解析异常'), ('program_error','程序运行异常')]:
                (reports/'latest_collection_status.json').write_text(json.dumps({'started_at':'2026-10-09T08:00:00+08:00',
                    'delivery_slot':'morning','summary':expected, 'markets':{'US': {'index_errors': {'US_DJI': {'category':category,'user_reason':expected}}}}}))
                draft = _failure_draft(args, {'recipient':'user@example.com','transport':'smtp','host':'smtp.example.com','sender':'user@example.com'})
                self.assertIn(expected,draft['subject'])
                self.assertNotIn('Traceback', draft['body'])

    def test_deferred_collection_never_opens_production_database(self):
        from index_valuation import cli
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'state.sqlite'
            with mock.patch.object(cli, 'IndexValuationService') as service, mock.patch.object(collectors, 'collect_us_indices', return_value=rows()):
                code = cli.main(['--db', str(path), 'collect', '--market', 'US', '--defer-report'])
            self.assertEqual(code, 0)
            service.assert_not_called()
            self.assertFalse(path.exists())

    def test_treasury_alternative_keeps_observation_date_and_percent_units(self):
        xml = b'<feed xmlns:m="http://schemas.microsoft.com/ado/2007/08/dataservices/metadata" xmlns:d="http://schemas.microsoft.com/ado/2007/08/dataservices"><m:properties><d:NEW_DATE>2026-10-08T00:00:00</d:NEW_DATE><d:BC_10YEAR>4.20</d:BC_10YEAR></m:properties></feed>'
        response = mock.Mock(content=xml)
        with mock.patch.object(collectors.requests, 'get', return_value=response) as get:
            result = collectors._treasury_10y(pd.Timestamp(DAY))
        self.assertAlmostEqual(result.iloc[0]['risk_free_10y'], .042)
        self.assertEqual(str(result.iloc[0]['risk_free_as_of_date'].date()), DAY)
        self.assertEqual(get.call_args.kwargs['timeout'], (4, 10))

    def test_sessions_distinguish_holiday_and_unclosed_from_provider_missing(self):
        at=dt.datetime(2026,10,9,8,tzinfo=ZoneInfo('Asia/Shanghai'))
        self.assertEqual(session_context(at,'US')['required_trade_date'],DAY)
        self.assertEqual(session_context(at,'CN')['state'],'session_not_closed')
        holiday=dt.datetime(2026,10,5,20,tzinfo=ZoneInfo('Asia/Shanghai'))
        self.assertEqual(session_context(holiday,'CN')['state'],'non_trading_day')
        self.assertEqual(session_context(holiday,'CN')['required_trade_date'],'2026-09-30')


if __name__ == '__main__':
    unittest.main()
