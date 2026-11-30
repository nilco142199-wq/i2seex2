"""
GeminiClient – minimal Google Gemini API client (Python standard library only).

Used to really "watch" an uploaded class recording (audio + picture) and summarise it.
Flow (Gemini Files API, see https://ai.google.dev/gemini-api/docs/video-understanding):
  1. Resumable upload of the video file          POST {base}/upload/v1beta/files
  2. Wait until the file is processed (ACTIVE)   GET  {base}/v1beta/files/{id}
  3. Ask the model, with a JSON response schema  POST {base}/v1beta/models/{model}:generateContent

Configuration (environment variables):
  GEMINI_API_KEY   – required for real summaries (free key: https://aistudio.google.com/apikey)
  GEMINI_MODEL     – optional, model to try first (default: newest Flash in DEFAULT_MODELS)
  GEMINI_API_BASE  – optional, API address (tests point it at a local fake server)
"""
import base64
import json
import os
import re
import ssl
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, List, Optional


def _ssl_context() -> ssl.SSLContext:
    """
    HTTPS context that verifies Google's certificate.
    Python from python.org on macOS ships without root certificates ("CERTIFICATE_VERIFY_FAILED")
    until 'Install Certificates.command' is run. Instead of turning verification off, fall back to
    certifi (if installed) or the operating system's own certificate bundle.
    """
    ctx = ssl.create_default_context()
    if ctx.cert_store_stats().get("x509_ca", 0) == 0:
        candidates = []
        try:
            import certifi  # optional
            candidates.append(certifi.where())
        except ImportError:
            pass
        candidates += ["/etc/ssl/cert.pem", "/etc/ssl/certs/ca-certificates.crt",
                       "/etc/pki/tls/certs/ca-bundle.crt", "/usr/local/etc/openssl/cert.pem",
                       "/opt/homebrew/etc/openssl@3/cert.pem"]
        for path in candidates:
            if path and os.path.exists(path):
                try:
                    ctx.load_verify_locations(cafile=path)
                    break
                except (ssl.SSLError, OSError):
                    continue
    return ctx


_SSL = _ssl_context()


class GeminiError(Exception):
    """Readable error for the instructor (shown in the UI)."""


class GeminiClient:
    # Tried in order; a model name that no longer exists (404) falls through to the next one.
    DEFAULT_MODELS = ["gemini-3.8-flash", "gemini-3.7-flash", "gemini-3.6-flash", "gemini-2.5-flash",
                      "gemini-2.5-flash-lite"]
    TRANSIENT_STATUSES = (429, 500, 502, 503, 504)   # "try again later" answers
    retry_delays = (3,)                                # one quick retry, then the next (healthy) model
    MAX_FREE_TIER_BYTES = 2 * 1024 ** 3  # Files API: 2 GB per file on the free tier

    DEFAULT_BASE = "https://generativelanguage.googleapis.com"

    def __init__(self, api_key: Optional[str] = None, base_url: Optional[str] = None,
                 model: Optional[str] = None, request_timeout: int = 300):
        self.api_key = (api_key or os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()
        self.base_url = (base_url or os.environ.get("GEMINI_API_BASE") or self.DEFAULT_BASE).rstrip("/")
        self.discover = self.base_url == self.DEFAULT_BASE   # ask Google which models exist (tests use a fixed list)
        preferred = model or os.environ.get("GEMINI_MODEL")
        self.models: List[str] = list(dict.fromkeys(([preferred] if preferred else []) + self.DEFAULT_MODELS))
        self.request_timeout = request_timeout
        self.last_model_used: Optional[str] = None
        self.poll_seconds = 5.0  # how often to check whether Google finished processing the video

    @property
    def enabled(self) -> bool:
        return bool(self.api_key)

    # ------------------------------------------------------------------ HTTP helpers
    def _request(self, method: str, url: str, body=None, headers: Optional[Dict[str, str]] = None,
                 timeout: Optional[int] = None):
        req = urllib.request.Request(url, data=body, method=method)
        req.add_header("x-goog-api-key", self.api_key)
        for k, v in (headers or {}).items():
            req.add_header(k, v)
        try:
            resp = urllib.request.urlopen(req, timeout=timeout or self.request_timeout, context=_SSL)
            return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers or {}), e.read()
        except (TimeoutError, OSError) as e:
            reason = getattr(e, "reason", e)
            if isinstance(e, urllib.error.URLError) and not isinstance(reason, TimeoutError) \
                    and "timed out" not in str(reason):
                # no connection at all (offline, DNS, proxy, firewall) – retrying will not help
                raise GeminiError(f"Cannot reach the Gemini API ({reason}). Check the internet connection.")
            if isinstance(e, TimeoutError) or "timed out" in str(e):   # slow answer → treat like "busy", retry
                return 504, {}, b'{"error": {"message": "Gemini did not answer in time."}}'
            # connection dropped / reset in the middle → also temporary on Google's side, try again / next model
            return 503, {}, json.dumps({"error": {"message": f"Connection to Gemini was interrupted ({e})."}}).encode()
        except urllib.error.URLError as e:
            raise GeminiError(f"Cannot reach the Gemini API ({e.reason}). Check the internet connection.")

    @staticmethod
    def _error_text(status: int, raw: bytes) -> str:
        try:
            msg = json.loads(raw.decode("utf-8")).get("error", {}).get("message", "")
        except Exception:
            msg = raw[:200].decode("utf-8", "replace")
        if status in (401, 403):
            return f"Gemini rejected the API key ({status}). Check GEMINI_API_KEY. {msg}".strip()
        if status == 429:
            return f"Gemini quota exceeded (429) – wait a minute or use another key. {msg}".strip()
        return f"Gemini API error {status}: {msg}".strip()

    # ------------------------------------------------------------------ which models does this key have?
    _discovered: Optional[List[str]] = None

    def available_models(self) -> List[str]:
        """
        Asks Google which Flash models this key can use (ListModels) instead of guessing names.
        Order: the GEMINI_MODEL from .env first, then stable before preview, newest version first.
        Falls back to DEFAULT_MODELS if the list cannot be read.
        """
        if self._discovered is not None:
            return self._discovered
        found: List[str] = []
        try:
            status, _, raw = self._request("GET", f"{self.base_url}/v1beta/models?pageSize=200", timeout=15)
            if status == 200:
                for m in json.loads(raw.decode("utf-8")).get("models", []):
                    name = m.get("name", "").replace("models/", "")
                    if ("generateContent" in m.get("supportedGenerationMethods", [])
                            and name.startswith("gemini-") and "flash" in name
                            and not any(x in name for x in ("image", "tts", "audio", "live", "embedding", "thinking-exp"))):
                        found.append(name)
        except (GeminiError, ValueError):
            found = []

        def rank(name: str):
            ver = re.search(r"gemini-(\d+(?:\.\d+)?)", name)
            v = float(ver.group(1)) if ver else 0.0
            unstable = any(x in name for x in ("preview", "exp", "latest"))
            lite = "lite" in name
            return (unstable, lite, -v, name)

        ordered = sorted(set(found), key=rank)
        pinned = [m for m in self.models[:1] if os.environ.get("GEMINI_MODEL") and m in (ordered or [m])]
        self._discovered = list(dict.fromkeys(pinned + ordered)) or list(self.models)
        print("  🤖 Gemini models for this key: " + ", ".join(self._discovered[:6]), flush=True)
        return self._discovered

    # ------------------------------------------------------------------ Files API
    def upload_file(self, path: str, mime_type: str, display_name: str) -> Dict[str, Any]:
        """Resumable upload (start + upload/finalize). Returns the File resource."""
        size = os.path.getsize(path)
        if size > self.MAX_FREE_TIER_BYTES:
            raise GeminiError("The video is larger than 2 GB (Gemini free-tier limit). Compress it or cut it.")

        start_body = json.dumps({"file": {"display_name": display_name[:120]}}).encode("utf-8")
        status, headers, raw = self._request("POST", f"{self.base_url}/upload/v1beta/files", start_body, {
            "X-Goog-Upload-Protocol": "resumable",
            "X-Goog-Upload-Command": "start",
            "X-Goog-Upload-Header-Content-Length": str(size),
            "X-Goog-Upload-Header-Content-Type": mime_type,
            "Content-Type": "application/json",
        })
        upload_url = next((v for k, v in headers.items() if k.lower() == "x-goog-upload-url"), None)
        if status >= 300 or not upload_url:
            raise GeminiError(self._error_text(status, raw))

        with open(path, "rb") as fh:  # streamed by http.client, never fully in memory
            status, _, raw = self._request("POST", upload_url, fh, {
                "Content-Length": str(size),
                "X-Goog-Upload-Offset": "0",
                "X-Goog-Upload-Command": "upload, finalize",
            }, timeout=max(self.request_timeout, 1800))
        if status >= 300:
            raise GeminiError(self._error_text(status, raw))
        file_info = json.loads(raw.decode("utf-8")).get("file") or {}
        if not file_info.get("uri"):
            raise GeminiError("Gemini did not return a file URI after the upload.")
        return file_info

    def wait_until_active(self, file_info: Dict[str, Any], poll_seconds: Optional[float] = None,
                          max_wait_seconds: int = 1800,
                          on_poll: Optional[Callable[[str], None]] = None) -> Dict[str, Any]:
        """Videos are processed by Google before they can be used; poll until ACTIVE."""
        name = file_info.get("name")
        poll_seconds = self.poll_seconds if poll_seconds is None else poll_seconds
        deadline = time.time() + max_wait_seconds
        info = file_info
        while True:
            state = info.get("state", "STATE_UNSPECIFIED")
            if state == "ACTIVE":
                return info
            if state == "FAILED":
                raise GeminiError("Gemini could not process this video file (state FAILED).")
            if time.time() > deadline:
                raise GeminiError("Gemini took too long to process the video.")
            if on_poll:
                on_poll(state)
            time.sleep(poll_seconds)
            status, _, raw = self._request("GET", f"{self.base_url}/v1beta/{name}")
            if status >= 300:
                raise GeminiError(self._error_text(status, raw))
            payload = json.loads(raw.decode("utf-8"))
            info = payload.get("file", payload)

    # ------------------------------------------------------------------ generateContent
    # Models that just failed are skipped for a while (shared by every request of this server):
    # no answer → 10 min, quota used up → 5 min, model not found → 24 h.
    _cooldown: Dict[str, float] = {}
    COOLDOWN_SECONDS = {504: 600, 429: 300, 404: 86400}

    def _cool(self, model: str, status: int) -> None:
        secs = self.COOLDOWN_SECONDS.get(status) or (120 if status in (500, 502, 503) else None)
        if secs:
            GeminiClient._cooldown[model] = time.time() + secs
            GeminiClient._health.pop(model, None)

    # Health check: every few minutes all models get a tiny request AT THE SAME TIME; real jobs then go to
    # the models that answered, fastest first. (Google's newest models are often overloaded or hang.)
    _health: Dict[str, float] = {}      # model -> seconds it took to answer (models that failed are absent)
    _health_checked_at = 0.0
    _health_lock = threading.Lock()
    HEALTH_TTL = 600
    probe_timeout = 12

    def _probe(self, model: str) -> Optional[float]:
        body = json.dumps({"contents": [{"role": "user", "parts": [{"text": "Reply with JSON: {\"answer\": \"ok\"}"}]}],
                           "generationConfig": {"temperature": 0, "maxOutputTokens": 20}}).encode("utf-8")
        t = time.monotonic()
        try:
            status, _, _ = self._request("POST", f"{self.base_url}/v1beta/models/{model}:generateContent",
                                         body, {"Content-Type": "application/json"}, timeout=self.probe_timeout)
        except GeminiError:
            return None
        if status != 200:
            self._cool(model, status)
            return None
        return time.monotonic() - t

    def _check_health(self, models: List[str]) -> None:
        with GeminiClient._health_lock:
            if time.time() - GeminiClient._health_checked_at < self.HEALTH_TTL and GeminiClient._health:
                return
            results: Dict[str, float] = {}

            def run(m: str) -> None:
                took = self._probe(m)
                if took is not None:
                    results[m] = took

            threads = [threading.Thread(target=run, args=(m,), daemon=True) for m in models[:8]]
            for th in threads:
                th.start()
            for th in threads:
                th.join(self.probe_timeout + 3)
            GeminiClient._health = dict(results)
            GeminiClient._health_checked_at = time.time()
            ok = ", ".join(f"{m} {t:.1f}s" for m, t in sorted(results.items(), key=lambda kv: kv[1])) or "none"
            print(f"  🩺 Gemini health check – answering now: {ok}", flush=True)

    def _model_order(self) -> List[str]:
        models = self.available_models() if self.discover else list(self.models)
        if self.discover:
            self._check_health(models)
            healthy = GeminiClient._health
            if healthy:
                pinned = models[0] if os.environ.get("GEMINI_MODEL") else None
                good = sorted(healthy, key=lambda m: (m != pinned, healthy[m]))
                models = good + [m for m in models if m not in healthy]   # untested / failed ones last
        now = time.time()
        ready = [m for m in models if GeminiClient._cooldown.get(m, 0) <= now]
        return ready or models          # everything cooling down → try them all anyway

    max_generate_seconds = 300      # whole generate() call, including all retries
    attempt_timeout = 120           # one request; a model that has not answered by then is skipped
    thinking_budget = 1024          # newer Gemini models "think" before answering – keep it short (faster)

    def generate(self, parts: List[Dict[str, Any]], response_schema: Optional[Dict[str, Any]] = None,
                 temperature: float = 0.3, on_status: Optional[Callable[[str], None]] = None,
                 max_seconds: Optional[float] = None) -> str:
        """Calls generateContent, falling back through self.models on 404 (retired model name).
        on_status(text) is told what is happening (shown on the page); gives up after max_seconds."""
        say = on_status or (lambda _msg: None)
        deadline = time.monotonic() + (max_seconds or self.max_generate_seconds)
        body: Dict[str, Any] = {
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": {"temperature": temperature},
        }
        if response_schema:
            body["generationConfig"]["responseMimeType"] = "application/json"
            body["generationConfig"]["responseSchema"] = response_schema
        with_thinking = dict(body, generationConfig=dict(body["generationConfig"],
                                                         thinkingConfig={"thinkingBudget": self.thinking_budget}))
        plain_data = json.dumps(body).encode("utf-8")
        thinking_data = json.dumps(with_thinking).encode("utf-8")
        no_thinking_models = set()     # models that rejected thinkingConfig (400) → sent without it

        last_error = "No Gemini model available."
        busy_error = None
        # Google sometimes answers 503 "high demand" / 429 / 500 for a while. Each model is retried
        # with growing pauses, then the next model is tried; then the whole list once more.
        for round_no in range(2):
            for model in self._model_order():
                for attempt, pause in enumerate([0] + list(self.retry_delays)):
                    remaining = deadline - time.monotonic()
                    if remaining <= 5:
                        raise GeminiError("Google's Gemini servers did not answer in time "
                                          f"({int(max_seconds or self.max_generate_seconds)} s, several models tried). "
                                          "Please try again in a few minutes."
                                          + (f" Last answer: {busy_error}" if busy_error else ""))
                    if pause:
                        wait = min(pause * (round_no + 1), max(0, remaining - 10))
                        say(f"Google's servers are busy – trying again in {int(wait)} s ({model})…")
                        time.sleep(wait)
                    say(f"Gemini is working ({model})…" if attempt == 0 and round_no == 0 and not busy_error
                        else f"Google is busy – attempt {attempt + 1} with {model}…")
                    data = plain_data if model in no_thinking_models else thinking_data
                    t_start = time.monotonic()
                    status, _, raw = self._request("POST", f"{self.base_url}/v1beta/models/{model}:generateContent",
                                                   data, {"Content-Type": "application/json"},
                                                   timeout=max(1, int(min(self.attempt_timeout, deadline - time.monotonic()))))
                    if status == 400 and b"thinking" in raw.lower() and model not in no_thinking_models:
                        no_thinking_models.add(model)        # this model has no thinking settings → plain request
                        status, _, raw = self._request("POST", f"{self.base_url}/v1beta/models/{model}:generateContent",
                                                       plain_data, {"Content-Type": "application/json"},
                                                       timeout=max(1, int(min(self.attempt_timeout, deadline - time.monotonic()))))
                    print(f"  · Gemini {model}: HTTP {status} after {time.monotonic() - t_start:.0f} s", flush=True)
                    if status in self.TRANSIENT_STATUSES:
                        busy_error = self._error_text(status, raw)
                        print(f"  ⏳ Gemini {model}: {busy_error[:140]}", flush=True)
                        if status in (504, 429):
                            self._cool(model, status)
                            break                     # no answer in time / quota used up → next model
                        continue                      # busy → retry the same model after a pause
                    break
                else:
                    self._cool(model, status)
                    continue                          # still busy after all retries → next model
                if status in (504, 429):
                    continue                          # timed out / quota → next model
                if status == 404:
                    self._cool(model, 404)
                    last_error = f"Model {model} not found"
                    continue
                if status >= 300:
                    raise GeminiError(self._error_text(status, raw))
                payload = json.loads(raw.decode("utf-8"))
                try:
                    text = "".join(p.get("text", "") for p in payload["candidates"][0]["content"]["parts"])
                except (KeyError, IndexError, TypeError):
                    reason = (payload.get("promptFeedback") or {}).get("blockReason") or "empty response"
                    raise GeminiError(f"Gemini returned no text ({reason}).")
                self.last_model_used = model
                return text
            if busy_error is None:
                break                                 # nothing was busy – a second round won't help
        if busy_error:
            raise GeminiError("Google's Gemini servers are overloaded right now (tried every model several times). "
                              "Please upload again in a few minutes. Details: " + busy_error)
        raise GeminiError(last_error)

    # ------------------------------------------------------------------ lecture-specific prompts
    SUMMARY_SCHEMA: Dict[str, Any] = {
        "type": "OBJECT",
        "properties": {
            "title": {"type": "STRING"},
            "duration": {"type": "STRING"},
            "executive_summary": {"type": "STRING"},
            "chapters": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {
                "timestamp": {"type": "STRING"}, "title": {"type": "STRING"}, "description": {"type": "STRING"}},
                "required": ["timestamp", "title", "description"]}},
            "key_takeaways": {"type": "ARRAY", "items": {"type": "STRING"}},
            "action_items": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {
                "task": {"type": "STRING"}, "assignee": {"type": "STRING"}, "due_date": {"type": "STRING"}},
                "required": ["task"]}},
            "transcript_highlights": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {
                "timestamp": {"type": "STRING"}, "speaker": {"type": "STRING"}, "text": {"type": "STRING"}},
                "required": ["timestamp", "text"]}},
            "topics": {"type": "ARRAY", "items": {"type": "STRING"}},
        },
        "required": ["executive_summary", "chapters", "key_takeaways"],
    }

    @staticmethod
    def _language_rule(language: str) -> str:
        if language == "he":
            return "Write every text field in Hebrew."
        if language == "en":
            return "Write every text field in English."
        return "Write every text field in the main language spoken in the lecture."

    def summarize_lecture(self, file_info: Dict[str, Any], title_hint: str = "", topic_hint: str = "",
                          language: str = "auto", on_status: Optional[Callable[[str], None]] = None) -> Dict[str, Any]:
        prompt = (
            "You are a teaching assistant. Watch and listen to this recorded university lecture and summarise it "
            "for the students and the lecturer. Base everything ONLY on what is actually said and shown in the "
            "video – do not invent content. "
            f"{self._language_rule(language)} "
            "Return: a short title; the video duration (H:MM:SS or MM:SS); an executive summary (5-8 sentences); "
            "chapters with start timestamps (MM:SS or H:MM:SS) covering the whole lecture; 4-8 key takeaways; "
            "action items the lecturer gave (homework, deadlines, reading) – empty list if none; "
            "3-6 short verbatim highlights with timestamps and speaker ('Lecturer' or 'Student'); 3-6 topic tags. "
            + (f"Lecture title given by the lecturer: {title_hint}. " if title_hint else "")
            + (f"Expected topic: {topic_hint}. " if topic_hint else "")
        )
        text = self.generate([
            {"file_data": {"mime_type": file_info.get("mimeType", "video/mp4"), "file_uri": file_info["uri"]}},
            {"text": prompt},
        ], response_schema=self.SUMMARY_SCHEMA, on_status=on_status,
            max_seconds=max(self.max_generate_seconds, 420))   # a long lecture takes Gemini longer
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            raise GeminiError("Gemini's answer was not valid JSON – try again.")

    def ask_about_lecture(self, file_uri: str, mime_type: str, question: str) -> Dict[str, str]:
        schema = {"type": "OBJECT", "properties": {
            "answer": {"type": "STRING"}, "timestamp": {"type": "STRING"}}, "required": ["answer"]}
        text = self.generate([
            {"file_data": {"mime_type": mime_type, "file_uri": file_uri}},
            {"text": "Answer the student's question using ONLY this lecture recording. Answer in the language of "
                     "the question. If the lecture does not cover it, say so. Give the timestamp (MM:SS) where it "
                     f"is discussed, or an empty string. Question: {question}"},
        ], response_schema=schema)
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return {"answer": text.strip(), "timestamp": ""}

    # ------------------------------------------------------------------ homework review
    _EVIDENCE = {"type": "OBJECT", "properties": {
        "file": {"type": "STRING"}, "line": {"type": "INTEGER"}}, "required": ["file"]}
    REVIEW_SCHEMA: Dict[str, Any] = {
        "type": "OBJECT",
        "properties": {
            "summary": {"type": "STRING"},
            "overall_score": {"type": "INTEGER"},
            "grade_explanation": {"type": "STRING"},
            "scores": {"type": "OBJECT", "properties": {
                "requirements": {"type": "INTEGER"}, "oop_design": {"type": "INTEGER"},
                "solid": {"type": "INTEGER"}, "code_quality": {"type": "INTEGER"},
                "testing": {"type": "INTEGER"}, "documentation": {"type": "INTEGER"}},
                "required": ["requirements", "oop_design", "solid", "code_quality", "testing", "documentation"]},
            "requirements": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {
                "requirement": {"type": "STRING"},
                "status": {"type": "STRING", "enum": ["met", "partial", "missing"]},
                "points": {"type": "NUMBER"}, "max_points": {"type": "NUMBER"},
                "evidence": {"type": "ARRAY", "items": _EVIDENCE},
                "comment": {"type": "STRING"}}, "required": ["requirement", "status", "points", "max_points", "comment"]}},
            "solid": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {
                "principle": {"type": "STRING"},
                "status": {"type": "STRING", "enum": ["pass", "warning", "fail", "not_applicable"]},
                "evidence": {"type": "ARRAY", "items": _EVIDENCE},
                "comment": {"type": "STRING"}}, "required": ["principle", "status", "comment"]}},
            "design_patterns": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {
                "name": {"type": "STRING"},
                "evidence": {"type": "ARRAY", "items": _EVIDENCE},
                "explanation": {"type": "STRING"}}, "required": ["name", "evidence", "explanation"]}},
            "issues": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {
                "severity": {"type": "STRING", "enum": ["high", "medium", "low"]},
                "file": {"type": "STRING"}, "line": {"type": "INTEGER"},
                "problem": {"type": "STRING"}, "fix": {"type": "STRING"}},
                "required": ["severity", "file", "problem", "fix"]}},
            "strengths": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {
                "text": {"type": "STRING"}, "evidence": {"type": "ARRAY", "items": _EVIDENCE}},
                "required": ["text"]}},
        },
        "required": ["summary", "overall_score", "grade_explanation", "scores", "requirements", "solid", "design_patterns",
                     "issues", "strengths"],
    }

    def review_homework(self, code_text: str, requirements: str, student_name: str = "",
                        language: str = "en", assignment_pdf: Optional[bytes] = None,
                        on_status: Optional[Callable[[str], None]] = None) -> Dict[str, Any]:
        """Grades one submission. code_text = file tree + numbered file contents (CodeBundle).
        The assignment is either text (requirements) or a PDF that Gemini reads itself."""
        lang = "Write every text field in Hebrew." if language == "he" else "Write every text field in English."
        prompt = (
            "HOMEWORK REVIEW. You are a strict but fair teaching assistant in an Object-Oriented Programming and "
            "Software Engineering course. Review the student's submission below against the assignment "
            "requirements.\n"
            "RULES – follow them exactly:\n"
            "1. Use ONLY the files shown below. Never assume code, files, tests or documents that are not shown.\n"
            "2. Every requirement, SOLID verdict, design pattern, issue and strength must cite evidence: the exact "
            "file path as written in the FILE TREE, and the line number when relevant (the numbers before '|').\n"
            "3. If something required is not in the files, mark it 'missing' – do not guess that it exists.\n"
            "4. Report a design pattern only if its structure is really in the code; otherwise return an empty list.\n"
            "5. Scores are 0-100 and must match the findings (missing requirements → low requirements score).\n"
            "6. Issues: the most important 3-10 real problems, each with a concrete fix. Strengths: 2-5.\n"
            "7. GRADE: split the assignment into its requirements. If the assignment gives points or percentages, use "
            "exactly those as max_points; otherwise share 100 points sensibly. points = what the submission earns for "
            "that requirement (missing → 0). overall_score = the sum of points scaled to 0-100. grade_explanation = "
            "two or three sentences: why this grade and what would raise it most – do not write the total as a number.\n"
            f"8. {lang}\n\n"
            + ("ASSIGNMENT REQUIREMENTS: the assignment is the attached PDF document. Read all of it.\n\n"
               if assignment_pdf else
               f"ASSIGNMENT REQUIREMENTS:\n{requirements.strip() or 'General OOP homework: correct, well-designed, tested and documented code.'}\n\n")
            + (f"STUDENT: {student_name}\n\n" if student_name else "")
            + "SUBMISSION:\n" + code_text
        )
        parts: List[Dict[str, Any]] = [{"text": prompt}]
        if assignment_pdf:
            parts.append({"inline_data": {"mime_type": "application/pdf",
                                          "data": base64.b64encode(assignment_pdf).decode("ascii")}})
        text = self.generate(parts, response_schema=self.REVIEW_SCHEMA, temperature=0.2, on_status=on_status)
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            raise GeminiError("Gemini's answer was not valid JSON – try again.")

    def compare_homework(self, review_a: Dict[str, Any], review_b: Dict[str, Any],
                         name_a: str, name_b: str, similarity_percent: int, language: str = "en") -> str:
        """Short written comparison of two reviews that already exist (no new facts are introduced)."""
        lang = "Answer in Hebrew." if language == "he" else "Answer in English."
        prompt = (
            "Compare these two homework reviews in 4-6 sentences for the lecturer: where each submission is "
            "stronger, which requirements one met and the other did not, and what each should fix first. Use only "
            f"the facts in the two reviews. {lang}\n"
            f"Measured code similarity between the two submissions: {similarity_percent}%.\n\n"
            f"REVIEW OF {name_a}:\n{json.dumps(review_a, ensure_ascii=False)[:20000]}\n\n"
            f"REVIEW OF {name_b}:\n{json.dumps(review_b, ensure_ascii=False)[:20000]}"
        )
        return self.generate([{"text": prompt}], temperature=0.2).strip()
