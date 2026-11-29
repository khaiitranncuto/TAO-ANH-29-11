"""Credential-free, atomic batch diagnostics."""
import copy
import json
import os
from pathlib import Path
import threading
import time
import uuid


class BatchReport:
    def __init__(self, directory, settings, accounts):
        self.lock = threading.RLock()
        self.run_id = time.strftime('%Y%m%d_%H%M%S') + '_' + uuid.uuid4().hex[:8]
        self.path = Path(directory) / self.run_id / 'image_generation_report.json'
        self.data = {'run_id': self.run_id, 'started_at': time.time(), 'finished_at': None,
                     'settings': copy.deepcopy(settings), 'accounts': [
                         {'id': a['id'], 'name': a.get('name', ''), 'browser': a.get('browser_key', ''),
                          'proxy_configured': bool(a.get('proxy'))} for a in accounts],
                     'events': [], 'jobs': []}
        self.write()

    def event(self, stage, account_id=0, job_id=0, **details):
        with self.lock:
            self.data['events'].append({'at': time.time(), 'stage': stage,
                'account_id': account_id, 'job_id': job_id, **details})
            self.write()

    def finish(self, jobs, accounts):
        with self.lock:
            self.data['finished_at'] = time.time()
            self.data['jobs'] = [{key: job.get(key) for key in
                ('id', 'status', 'account_id', 'detail', 'results', 'retry_count')} for job in jobs]
            for row in self.data['accounts']:
                account = next((a for a in accounts if a['id'] == row['id']), {})
                row.update({key: account.get(key) for key in
                    ('batch_completed', 'batch_failed', 'batch_startup_failed', 'health_issue', 'needs_check')})
            self.write()

    def write(self):
        with self.lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_suffix('.tmp')
            temporary.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding='utf-8')
            os.replace(temporary, self.path)
