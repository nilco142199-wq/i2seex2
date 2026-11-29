"""
Quick check of the Gemini connection – run it when summaries / homework grading do not finish:

    python3 tools/check_gemini.py

It reads GEMINI_API_KEY from .env (or the terminal), lists the Flash models your key can use, and sends
one short request to each of the first few, printing how long it took and what Google answered.
The key itself is never printed.
"""
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def load_env():
    path = os.path.join(ROOT, ".env")
    if os.path.exists(path):
        for line in open(path, encoding="utf-8"):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                k = k.replace("export ", "").strip()
                if k and not os.environ.get(k):
                    os.environ[k] = v.strip().strip('"').strip("'")


def main():
    load_env()
    from app.services.gemini_client import GeminiClient, GeminiError
    client = GeminiClient()
    if not client.enabled:
        print("❌ No GEMINI_API_KEY found (not in .env and not in the terminal).")
        return
    print(f"✅ API key found ({len(client.api_key)} characters).")
    models = client.available_models()
    if not models or models == client.DEFAULT_MODELS:
        print("⚠️  Could not read the model list from Google – check the internet connection and the key.")
    schema = {"type": "OBJECT", "properties": {"answer": {"type": "STRING"}}, "required": ["answer"]}
    import threading
    results = {}
    print(f"⏱  Testing {len(models)} models at the same time (max 25 s each)…", flush=True)

    def test(model):
        c = GeminiClient()
        c.models, c.discover = [model], False
        c.max_generate_seconds, c.attempt_timeout, c.retry_delays = 25, 25, ()
        t = time.monotonic()
        try:
            text = c.generate([{"text": "Reply with JSON: {\"answer\": \"ok\"}"}], response_schema=schema)
            results[model] = (True, time.monotonic() - t)
            print(f"✅ {model}: answered in {time.monotonic() - t:.1f} s → {text.strip()[:40]}", flush=True)
        except Exception as e:  # GeminiError or anything unexpected – show it
            results[model] = (False, time.monotonic() - t)
            print(f"❌ {model}: {str(e)[:180]} ({time.monotonic() - t:.0f} s)", flush=True)

    threads = [threading.Thread(target=test, args=(m,), daemon=True) for m in models[:8]]
    for th in threads:
        th.start()
    for th in threads:
        th.join(40)
    print()
    good = sorted((t, m) for m, (ok, t) in results.items() if ok)
    if good:
        best = good[0][1]
        print(f"👍 Gemini works. Fastest model: {best}. Add this line to .env:\n   GEMINI_MODEL={best}")
    else:
        print("👎 No model answered. Copy everything above and send it – it shows exactly what Google said.")


if __name__ == "__main__":
    main()
