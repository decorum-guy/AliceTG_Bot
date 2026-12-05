import json
import unittest

import httpx

from smart_home_mcp.samsung_updates import API_PATH, SamsungUpdater

REV = "9" * 40
ID = "samsung-" + REV
BASE = "http://127.0.0.1:18787"
KEY = "test-dedicated-connector-key" + "K" * 36


class UpdateClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_lost_response_reads_receipt_once(self):
        requests = []

        def upstream(request):
            requests.append((request.method, request.url.path))
            self.assertEqual(request.headers["Authorization"], f"Bearer {KEY}")
            if request.method == "POST":
                self.assertEqual(json.loads(request.content), {"revision": REV, "requestId": ID})
                raise httpx.ReadTimeout("response lost", request=request)
            return httpx.Response(200, json={"requestId": ID, "revision": REV, "status": "running"})

        updater = SamsungUpdater(BASE, KEY, transport=httpx.MockTransport(upstream))
        self.addAsyncCleanup(updater.close)
        self.assertEqual((await updater.request(REV, ID))["status"], "running")
        self.assertEqual(requests, [("POST", API_PATH + "/requests"), ("GET", API_PATH + "/requests/" + ID)])

    async def test_offline_keeps_identity_and_wrong_target_cannot_trigger_io(self):
        calls = []

        def offline(request):
            calls.append(request.method)
            raise httpx.ConnectError("fixture", request=request)

        updater = SamsungUpdater(BASE, KEY, transport=httpx.MockTransport(offline))
        self.addAsyncCleanup(updater.close)
        self.assertEqual((await updater.request(REV, "other-" + REV))["status"], "rejected")
        self.assertEqual(calls, [])
        result = await updater.request(REV, ID)
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(result["requestId"], ID)
        self.assertEqual(calls, ["POST", "GET"])
