# ShopCo

ShopCo, a demo shop with planted bugs for ABP (Agent Bug Protocol).

It is a small FastAPI, server-rendered web shop. The bugs are deliberate: ABP turns customer bug
reports into verdicts from an H computer-use agent replaying them on this shop, and proposes fixes
as pull requests here.

```bash
pip install -r requirements.txt
uvicorn shop.app:app --port 8001
```

`GET /logs?run=<tag>` returns the server-side request log (including 500s with an Error ID).
