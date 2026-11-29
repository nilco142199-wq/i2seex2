"""
Video Upload & AI Summarization Service.
A recorded lecture is uploaded to Google Gemini, which watches and listens to it and returns the
summary, chapters, takeaways and action items. Without GEMINI_API_KEY uploads are refused –
nothing is ever invented.
"""
from typing import Dict, Any, List, Optional
from datetime import datetime
import os
import threading
import uuid

from app.models.video_summary import VideoLecture, VideoChapter
from app.models.meeting_summary import ActionItem, TranscriptSnippet
from app.services.gemini_client import GeminiClient, GeminiError


class VideoSummaryService:
    """
    Manages video recordings, multi-modal LLM processing pipelines,
    and chapter-indexed lecture summaries.
    """
    def __init__(self, gemini: Optional[GeminiClient] = None):
        self._videos: Dict[str, VideoLecture] = {}
        self._gemini = gemini or GeminiClient()
        self._lock = threading.Lock()
        # The library starts empty: only recordings that were really uploaded are shown (no demo examples).

    # ------------------------------------------------------------------ real LLM pipeline
    def llm_status(self) -> Dict[str, Any]:
        """Shown in the UI so it is always clear whether summaries come from a real model."""
        return {
            "enabled": self._gemini.enabled,
            "provider": "Google Gemini" if self._gemini.enabled else None,
            "models": self._gemini.models,
            "hint": None if self._gemini.enabled else
                    "Set GEMINI_API_KEY before starting the server to summarise real recordings with Gemini.",
        }

    def start_video_job(self, file_path: str, filename: str, filesize_mb: float, title: str = "",
                        topic: str = "", language: str = "auto", mime_type: str = "video/mp4") -> Dict[str, Any]:
        """
        Registers the uploaded recording and processes it in a background thread:
        upload to Gemini → wait until processed → summarise. The browser polls /api/video/detail.
        Without an API key the upload is refused (returns {"success": False, "error": ...}).
        """
        if not self._gemini.enabled:
            try:
                os.remove(file_path)
            except OSError:
                pass
            return {"success": False, "error": "AI summaries are not available: the server has no GEMINI_API_KEY."}

        video_id = f"vid-{uuid.uuid4().hex[:6]}"
        clean_title = (title or os.path.splitext(filename)[0].replace("_", " ")).strip()
        lecture = VideoLecture(
            video_id=video_id, title=clean_title or "Class recording", filename=filename,
            filesize_mb=round(float(filesize_mb), 1), duration="—", upload_time="Just now",
            executive_summary="", chapters=[], key_takeaways=[], action_items=[], transcript_snippets=[],
            topics=[], ai_model="Google Gemini", engagement_score=None, status="processing", simulated=False,
        )
        lecture.stage = "Uploading the recording to Gemini…"
        lecture.mime_type = mime_type or "video/mp4"
        lecture.summary_language = language
        with self._lock:
            self._videos[video_id] = lecture
        threading.Thread(target=self._run_job, args=(lecture, file_path, title, topic, language), daemon=True).start()
        return lecture.to_dict()

    def _run_job(self, lecture: VideoLecture, file_path: str, title: str, topic: str, language: str) -> None:
        try:
            info = self._gemini.upload_file(file_path, lecture.mime_type, lecture.filename)
            lecture.stage = "Gemini is processing the video (picture + sound)…"
            info = self._gemini.wait_until_active(
                info, on_poll=lambda state: setattr(lecture, "stage", f"Gemini is processing the video… ({state.lower()})"))
            lecture.gemini_file_uri = info["uri"]
            lecture.mime_type = info.get("mimeType", lecture.mime_type)
            lecture.stage = "Gemini is watching the lecture and writing the summary…"
            result = self._gemini.summarize_lecture(
                info, title, topic, language,
                on_status=lambda msg: (setattr(lecture, "stage", msg.replace(
                    "Gemini is working", "Gemini is watching the lecture and writing the summary")),
                    print(f"  🎥 Video: {lecture.stage}", flush=True)))
            self._apply_summary(lecture, result, title)
            lecture.ai_model = f"Google Gemini ({self._gemini.last_model_used})"
            lecture.status, lecture.stage = "completed", ""
        except GeminiError as e:
            lecture.status, lecture.error, lecture.stage = "failed", str(e), ""
        except Exception as e:  # never leave a job stuck in "processing"
            lecture.status, lecture.error, lecture.stage = "failed", f"Unexpected error: {e}", ""
        finally:
            try:
                os.remove(file_path)
            except OSError:
                pass

    @staticmethod
    def _apply_summary(lecture: VideoLecture, r: Dict[str, Any], title_hint: str) -> None:
        lecture.title = (title_hint or r.get("title") or lecture.title).strip()
        lecture.duration = r.get("duration") or lecture.duration
        lecture.executive_summary = r.get("executive_summary", "").strip()
        lecture.chapters = [VideoChapter(c.get("timestamp", ""), c.get("title", ""), c.get("description", ""))
                            for c in r.get("chapters", []) if c.get("title")]
        lecture.key_takeaways = [t for t in r.get("key_takeaways", []) if t]
        lecture.action_items = [ActionItem(a.get("task", ""), a.get("assignee") or "All students",
                                           a.get("due_date") or "—", "pending")
                                for a in r.get("action_items", []) if a.get("task")]
        lecture.transcript_snippets = [
            TranscriptSnippet(h.get("timestamp", ""), h.get("speaker") or "Lecturer", h.get("text", ""), i == 0)
            for i, h in enumerate(r.get("transcript_highlights", [])) if h.get("text")]
        lecture.topics = [t.lstrip("#") for t in r.get("topics", []) if t]

    def get_all_videos(self) -> List[Dict[str, Any]]:
        return [v.to_dict() for v in self._videos.values()]

    def get_video_by_id(self, video_id: str) -> Optional[Dict[str, Any]]:
        video = self._videos.get(video_id)
        return video.to_dict() if video else None

    def ask_video_qa(self, video_id: str, question: str) -> Dict[str, Any]:
        """
        Interactive LLM Q&A tool allowing students/instructors to query the video content.
        """
        video = self._videos.get(video_id)
        if not video:
            return {"success": False, "error": "Video not found."}

        if video.gemini_file_uri and self._gemini.enabled and question.strip():
            try:
                res = self._gemini.ask_about_lecture(video.gemini_file_uri, video.mime_type, question.strip())
                return {"success": True, "video_id": video_id, "question": question,
                        "answer": res.get("answer", ""), "timestamp": res.get("timestamp", ""),
                        "ai_model": f"Google Gemini ({self._gemini.last_model_used})", "simulated": False}
            except GeminiError as e:
                return {"success": False, "video_id": video_id, "question": question,
                        "answer": f"Gemini could not answer: {e}", "timestamp": "", "ai_model": video.ai_model,
                        "simulated": False}

        if not question.strip():
            return {"success": False, "error": "Write a question."}
        return {"success": False, "error": "Questions can be asked only about recordings that Gemini summarised."}
