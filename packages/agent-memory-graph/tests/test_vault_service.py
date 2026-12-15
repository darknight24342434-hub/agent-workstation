import tempfile
import unittest
from pathlib import Path

from agent_memory_graph.access_service import AccessError
from agent_memory_graph.vault_service import VaultService


class VaultTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.vault = self.root / 'vault'
        self.vault.mkdir()
        (self.vault / 'Home.md').write_text('# Fleet\nOriginal handoff provenance', encoding='utf-8')
        self.service = VaultService(self.root / 'index.sqlite3', self.vault)
        self.entry = dict(title='Relay', content='Unique relay evidence', author='codex', project='fleet', source_ref='job://relay', idempotency_key='relay-1')

    def tearDown(self):
        self.temp.cleanup()

    def test_existing_vault_submit_and_readback(self):
        self.assertEqual(self.service.call('memory.search', {'query': 'provenance'})['count'], 1)
        created = self.service.call('memory.submit', self.entry, '203.0.113.7')
        read = self.service.call('memory.read', {'id': created['id']})
        self.assertIn('Unique relay evidence', read['content'])
        self.assertIn('203.0.113.7', read['content'])
        self.assertTrue(read['current'])
        repeated = self.service.call('memory.submit', self.entry, '203.0.113.7')
        self.assertEqual(created['id'], repeated['id'])
        self.assertFalse(repeated['created'])

    def test_manual_edit_preserved_and_old_revision_rejected(self):
        created = self.service.call('memory.submit', self.entry)
        path = Path(created['vault_path'])
        path.write_text('# Human edit\nReplacement provenance', encoding='utf-8')
        repeated = self.service.call('memory.submit', self.entry)
        self.assertEqual(path.read_text(encoding='utf-8'), '# Human edit\nReplacement provenance')
        self.assertNotEqual(repeated['id'], created['id'])
        with self.assertRaises(AccessError) as caught:
            self.service.call('memory.propose_update', {**self.entry, 'target_id': created['id'], 'expected_content_hash': created['content_hash'], 'idempotency_key': 'update-1'})
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(self.service.call('memory.search', {'query': 'Replacement'})['count'], 1)


if __name__ == '__main__':
    unittest.main()
