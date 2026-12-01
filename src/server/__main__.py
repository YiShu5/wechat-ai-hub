"""从项目根目录执行 uv run python -m src.server。"""

import uvicorn


if __name__ == "__main__":
    uvicorn.run("src.server.app:app", host="127.0.0.1", port=8000, workers=1)
