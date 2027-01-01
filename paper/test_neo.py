import unittest
from unittest.mock import Mock
import neo_market as m


class Instrument(unittest.TestCase):
    def test_uid_increment(self):
        api=Mock()
        api.request.return_value={"instrument":{"uid":"btc","ticker":"BTCUSDperpA",
                                               "minPriceIncrement":{"units":"0","nano":100000000}}}
        self.assertEqual(m.display(m.increment(api,"","btc")),"0,1")
        with self.assertRaises(ValueError):
            m.increment(api,"","other")
        self.assertEqual(m.display(m.nanos({"nano":200000000})),"0,2")
        self.assertEqual(m.display(m.nanos({"units":"10"})),"10")
        for value in ({},{"nano":-1},{"nano":10**9}):
            with self.assertRaises(ValueError):
                m.nanos(value)
