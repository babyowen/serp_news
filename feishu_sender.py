"""Send Feishu interactive cards via lark-cli or the Open Platform API."""
import logging
import os
import subprocess

logger = logging.getLogger(__name__)

DEFAULT_LARK_CLI_PATH = "/Users/babyowen/.nvm/versions/node/v24.11.0/bin/lark-cli"
FEISHU_TOKEN_URL = "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal"
FEISHU_MESSAGE_URL = "https://open.feishu.cn/open-apis/im/v1/messages"


def _send_feishu_via_cli(card_json, user_id, lark_cli):
    """lark-cli 方式（本机优先）。返回 True/False；CLI 不存在返回 None 表示降级。"""
    if not (lark_cli and os.path.exists(lark_cli)):
        return None
    try:
        result = subprocess.run(
            [lark_cli, "im", "+messages-send", "--as", "bot",
             "--user-id", user_id,
             "--msg-type", "interactive", "--content", card_json],
            capture_output=True, text=True, timeout=30, env=os.environ
        )
        if result.returncode == 0:
            return True
        logger.error(f"lark-cli exit={result.returncode}: "
                     f"{result.stderr[:200]}")
        return False
    except Exception as e:
        logger.error(f"lark-cli exception: {type(e).__name__}: {e}")
        return False


def _send_feishu_via_api(card_json, user_id, app_id, app_secret, *, message_uuid=None):
    """飞书开放平台 API 方式（Linux 服务器，纯 Python 无需 Node.js）。

    1. 用 app_id/app_secret 换 tenant_access_token
    2. 调 /im/v1/messages 发 interactive 卡片
    """
    try:
        import requests
    except ImportError:
        logger.error("requests not installed")
        return False

    try:
        r = requests.post(
            FEISHU_TOKEN_URL,
            json={"app_id": app_id, "app_secret": app_secret},
            timeout=10,
        )
        token = (r.json() or {}).get("tenant_access_token")
        if not token:
            logger.error(f"API token exchange failed: {r.text[:200]}")
            return False

        r = requests.post(
            FEISHU_MESSAGE_URL,
            params={"receive_id_type": "open_id"},
            headers={"Authorization": f"Bearer {token}"},
            json={
                "receive_id": user_id,
                "msg_type": "interactive",
                "content": card_json,
                **({"uuid": message_uuid} if message_uuid else {}),
            },
            timeout=10,
        )
        data = r.json() or {}
        if data.get("code") == 0:
            return True
        logger.error(f"API send failed: {data}")
        return False
    except Exception as e:
        logger.error(f"API exception: {type(e).__name__}: {e}")
        return False


def send_feishu(card_json, *, message_uuid=None):
    """发送飞书卡片。

    调度顺序：
    1. 若 LARK_CLI_PATH 存在且可执行 → 走 lark-cli（本机模式）
    2. 若 FEISHU_APP_ID/SECRET 配置 → 走开放平台 API（Linux 服务器）
    3. CLI 失败时也降级到 API
    4. 都没有则记录警告并返回 False

    指定 message_uuid 时优先使用 API，保留同一发送请求的去重标识。
    """
    user_id = os.getenv("FEISHU_USER_ID")
    if not user_id:
        logger.info("skipped (FEISHU_USER_ID not set)")
        print("[INFO] FEISHU_USER_ID 未配置，跳过通知")
        return False

    lark_cli = os.getenv("LARK_CLI_PATH", DEFAULT_LARK_CLI_PATH)
    app_id = os.getenv("FEISHU_APP_ID")
    app_secret = os.getenv("FEISHU_APP_SECRET")
    use_uuid_api = message_uuid and app_id and app_secret
    if not use_uuid_api and lark_cli and os.path.exists(lark_cli):
        result = _send_feishu_via_cli(card_json, user_id, lark_cli)
        if result is True:
            logger.info(f"sent via lark-cli to {user_id}")
            print(f"[INFO] 飞书通知已通过 lark-cli 发送给 {user_id}")
            return True
        if result is False:
            print("[WARN] lark-cli 发送失败，尝试 API 降级")

    if app_id and app_secret:
        options = {"message_uuid": message_uuid} if message_uuid else {}
        if _send_feishu_via_api(card_json, user_id, app_id, app_secret, **options):
            logger.info(f"sent via API to {user_id}")
            print(f"[INFO] 飞书通知已通过 API 发送给 {user_id}")
            return True
        print("[WARN] API 发送失败")
        return False

    print("[WARN] 未配置任何可用发送方式（需要 LARK_CLI_PATH 或 FEISHU_APP_ID/SECRET）")
    return False
