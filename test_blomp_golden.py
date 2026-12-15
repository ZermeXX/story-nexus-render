import json
import unittest
from pathlib import Path
from blomp_correlation_fixture import identity, decode, encode

class GoldenTests(unittest.TestCase):
    def test_shared_cases(self):
        f=json.loads((Path(__file__).parent/'tests/fixtures/blomp-golden-v1.json').read_text(encoding='utf-8'))
        self.assertIs(f['synthetic'],True)
        for c in f['cases']:
            with self.subTest(case=c['name']):
                expected=identity(f['request_id'],c['mode'],f['head_sha'],f['run_id'],f['head_sha'])
                if c['python']:
                    self.assertEqual(decode(encode(c['envelope']),expected),c['envelope'])
                else:
                    with self.assertRaises(ValueError):
                        decode(encode(c['envelope']),expected)
