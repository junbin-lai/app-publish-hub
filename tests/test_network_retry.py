"""连接层重试：只重试「连接没建立」，写操作不得重复发送。"""
import unittest
from unittest.mock import MagicMock, patch

import requests
from urllib3.connection import HTTPSConnection
from urllib3.exceptions import NewConnectionError

from app_store.stores import huawei


def connect_timeout():
    """构造 requests 在「连接阶段」超时的真实异常形态。"""
    reason = NewConnectionError(HTTPSConnection("connect-api.cloud.huawei.com"),
                                "Connection timed out")
    exc = requests.ConnectTimeout("connect timed out")
    exc.reason = reason
    return exc


class NetworkRetryTests(unittest.TestCase):
    def setUp(self):
        patcher = patch("time.sleep")
        self.sleep = patcher.start()
        self.addCleanup(patcher.stop)

    def test_retries_connection_failure(self):
        ok = MagicMock(status_code=200)
        with patch("requests.request", side_effect=[connect_timeout(), ok]) as request:
            self.assertIs(huawei._http_request("GET", "https://x/y"), ok)
        self.assertEqual(request.call_count, 2)
        # 连接超时必须快速失败，不能沿用 60s 读取超时
        self.assertEqual(request.call_args.kwargs["timeout"], (20, 60))

    def test_does_not_retry_read_timeout(self):
        read = requests.ReadTimeout("read timed out")
        read.reason = None
        with patch("requests.request", side_effect=read) as request:
            with self.assertRaises(requests.ReadTimeout):
                huawei._http_request("POST", "https://x/y")
        self.assertEqual(request.call_count, 1)

    def test_gives_up_after_retries(self):
        with patch("requests.request", side_effect=connect_timeout()) as request:
            with self.assertRaises(requests.ConnectTimeout):
                huawei._http_request("GET", "https://x/y")
        self.assertEqual(request.call_count, 3)

    def test_connection_failed_classification(self):
        self.assertTrue(huawei._connection_failed(connect_timeout()))
        self.assertFalse(huawei._connection_failed(requests.ReadTimeout("r")))

    def test_harmony_upload_reapplies_url_on_disconnect(self):
        """OBS 签名地址一次性：断连后必须重新申请，不能复用旧 URL。"""
        adapter = huawei.HuaweiAdapter({"apps": {}})
        applied = []

        def fake_get(_path, _params, _pkg):
            applied.append(len(applied) + 1)
            return {"urlInfo": {
                "url": f"https://obs.cn-north-2.myhuaweicloud.cn/f{len(applied)}",
                "method": "PUT", "objectId": f"obj{len(applied)}",
                "headers": {"Host": "obs.cn-north-2.myhuaweicloud.cn"},
            }}

        ok = MagicMock(status_code=200)
        stream = MagicMock()
        stream.tell.return_value = 10
        stream.__enter__.return_value = stream   # ProgressFile 是上下文管理器
        with patch.object(huawei.HuaweiAdapter, "_get", side_effect=fake_get), \
             patch.object(huawei.HuaweiAdapter, "_confirm_plan", return_value={}), \
             patch.object(huawei.HuaweiAdapter, "_put", return_value={"packageId": "pkg-1"}) as put_api, \
             patch("app_store.stores.huawei.ProgressFile", return_value=stream), \
             patch("os.path.getsize", return_value=10), \
             patch("requests.put", side_effect=[connect_timeout(), ok]) as put:
            adapter._upload_harmony("app", "pkg", "/tmp/f.app", "digest",
                                    {"harmony_version": {}})

        self.assertEqual(applied, [1, 2])        # 第二次重新申请了地址
        self.assertIn("/f2", put.call_args_list[-1].args[0])
        self.assertEqual(put_api.call_args.kwargs["body"]["objectId"], "obj2")


if __name__ == "__main__":
    unittest.main()
