"""最小连通性演示。不会读写借用记录。"""
import json
import os
from pathlib import Path
from urllib.error import URLError
from urllib.request import Request, urlopen

from dotenv import load_dotenv

load_dotenv(Path(__file__).with_name(".env"))


def ask(text):
    if not text.strip():
        raise ValueError("请先输入一句话。")
    url, key, model = [os.getenv("COURSE_" + name, "").strip()
                       for name in ("BASE_URL", "API_KEY", "MODEL")]
    if not (url.startswith("https://") and key and model):
        raise ValueError("请在本机 .env 填写 HTTPS 地址、密钥和模型名。")
    body = {"model": model, "messages": [{"role": "user", "content": text}]}
    request = Request(url.rstrip("/") + "/chat/completions",
                      data=json.dumps(body).encode(),
                      headers={"Content-Type": "application/json",
                               "Authorization": "Bearer " + key})
    try:
        with urlopen(request, timeout=40) as response:
            return json.load(response)["choices"][0]["message"]["content"]
    except (URLError, OSError, KeyError, ValueError, IndexError, TypeError) as exc:
        raise RuntimeError("调用未完成，请检查本地配置与网络。") from exc


if __name__ == "__main__":
    try:
        print(ask(input("输入一句话 > ")))
    except (ValueError, RuntimeError) as exc:
        print(exc)
