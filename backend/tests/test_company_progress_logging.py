import threading
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch
from app.services.company_information.progress_logging import emit, operation


class ProgressLoggingTests(unittest.TestCase):
    def test_logs_metadata_without_prompts(self):
        with patch('builtins.print') as output:
            emit(NS(output=Path('/jobs/task-id')),'coverage_check','progress',completed=2,total=5,budget_seconds_remaining=180.)
        text=output.call_args.args[0]
        self.assertIn('task-id',text)
        self.assertIn('180.0',text)
        self.assertNotIn('prompt',text)
        self.assertTrue(output.call_args.kwargs['flush'])

    def test_waiting_reports_live_budget_and_stops_before_completion(self):
        waited=threading.Event();events=[]
        def record(args,stage,event,**fields):
            events.append((event,fields))
            if event=='waiting':waited.set()
        with patch('app.services.company_information.progress_logging.emit',side_effect=record):
            with operation(NS(output=Path('/jobs/task')),'coverage_check',timeout=45.,interval=.001,
                           snapshot=lambda:{'calls_used':3,'budget_seconds_remaining':200.}):
                self.assertTrue(waited.wait(2))
        self.assertEqual(events[0][0],'started')
        self.assertEqual(events[-1][0],'completed')
        self.assertTrue(any(event=='waiting' for event,_ in events))
        self.assertTrue(all(fields['calls_used']==3 for _,fields in events))
        self.assertTrue(all('request_timeout_remaining_seconds' in fields for _,fields in events))

    def test_failure_reports_type_and_propagates_without_logging_error_text(self):
        with patch('app.services.company_information.progress_logging.emit') as output:
            with self.assertRaises(ValueError):
                with operation(NS(output=Path('/jobs/task')),'evidence_check'):
                    raise ValueError('private source text')
        self.assertEqual(output.call_args.args[2],'failed')
        self.assertEqual(output.call_args.kwargs['error_type'],'ValueError')
        self.assertNotIn('private source text',str(output.call_args))
