import io
import json
import os
import re
import time
from datetime import datetime, timezone
from typing import Optional, Dict, Any

from dotenv import load_dotenv
from langchain_core.prompts import ChatPromptTemplate
from langchain_openai import ChatOpenAI

from src.classifiers.schema import ClassificationResult
from src.classifiers.prompts import SYSTEM_PROMPT
from src.classifiers.taxonomy import LAXMIKANTH_8TH_EDITION
from src.storage.minio_client import MinIOStorage
from src.celery.api_key_pool import get_available_key, mark_key_rate_limited

load_dotenv()

GEMINI_OPENAI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"
DEFAULT_GEMINI_CLASSIFIER_MODEL = os.getenv(
    "GEMINI_CLASSIFIER_MODEL",
    os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite"),
)

GEMINI_CLASSIFIER_MODELS = [
    DEFAULT_GEMINI_CLASSIFIER_MODEL,
    "gemini-3.8-flash",
    "gemini-4-hydrogen",
]

BORDERLINE_CONFIDENCE_THRESHOLD = 0.75

# Tightened high-signal polity, governance, constitutional, legal, and foreign-policy cues
# (avoids broad commercial/R&D words like "agreement" or "commission" when confidence is high).
BORDERLINE_KEYWORDS = (
    "bilateral",
    "multilateral",
    "diplomatic",
    "summit",
    "treaty",
    "mou",
    "memorandum of understanding",
    "labour code",
    "labor code",
    "tribunal",
    "ordinance",
    "statute",
    "statutory",
    "constitutional",
    "constitution",
    "parliament",
    "lok sabha",
    "rajya sabha",
    "supreme court",
    "high court",
    "governor",
    "chief minister",
    "federal",
    "centre-state",
    "center-state",
    "inter-state",
    "interstate",
    "public health",
    "disaster management",
    "litigation",
    "arbitration",
    "mediation",
)


def _get_gemini_keys() -> list[str]:
    keys: list[str] = []
    for env_var in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GEMINI_API_KEYS"):
        raw = os.getenv(env_var, "")
        for part in raw.replace("\n", ",").split(","):
            k = part.strip()
            if k and k not in keys:
                keys.append(k)
    return keys


class GeminiClassifierAdapter:
    """Calls Google Gemini API via the OpenAI-compatible endpoint for structured classification."""

    PROVIDER = "gemini"
    MODEL = DEFAULT_GEMINI_CLASSIFIER_MODEL
    MAX_TOKENS = 5000

    def __init__(
        self,
        api_key: Optional[str] = None,
        model_name: str = DEFAULT_GEMINI_CLASSIFIER_MODEL,
        temperature: float = 0.1,
    ):
        env_keys = _get_gemini_keys()
        self.api_key = api_key or (env_keys[0] if env_keys else None)
        if not self.api_key:
            raise ValueError(
                "GEMINI_API_KEY (or GOOGLE_API_KEY) is not set. Please set it in your environment or pass api_key."
            )
        self.MODEL = model_name or DEFAULT_GEMINI_CLASSIFIER_MODEL
        self.temperature = temperature
        self.llm = self._build_llm(self.api_key, self.MODEL)
        self.structured_llm = self.llm.with_structured_output(ClassificationResult)
        self.prompt = ChatPromptTemplate.from_messages([
            ("system", SYSTEM_PROMPT),
            (
                "human",
                (
                    "Classify the following PIB article for Indian Polity & Governance relevance.\n\n"
                    "Use exactly one Laxmikanth chapter when the article is relevant.\n"
                    "If it is not relevant, set chapter_number, topic, and subtopic to null.\n"
                    "Use confidence between 0.50 and 0.74 for borderline Polity/Governance/Foreign Policy cases.\n\n"
                    "Keep the reason concise, no more than 25 words.\n"
                    "Return only the requested JSON object.\n\n"
                    "Laxmikanth chapters:\n{chapters}\n\n"
                    "Article title:\n{title}\n\n"
                    "Article text:\n{article_text}"
                ),
            ),
        ])
        self.chain = self.prompt | self.structured_llm

    def _build_llm(self, key: str, model: str) -> ChatOpenAI:
        return ChatOpenAI(
            model=model,
            api_key=key,
            base_url=GEMINI_OPENAI_BASE_URL,
            temperature=self.temperature,
            max_tokens=self.MAX_TOKENS,
            timeout=25.0,
        )

    @staticmethod
    def _chapter_text() -> str:
        return "\n".join(
            f"{number}. {name}"
            for number, name in LAXMIKANTH_8TH_EDITION.items()
        )

    def classify(
        self,
        record: Dict[str, Any],
        api_key: Optional[str] = None,
        model_name: Optional[str] = None,
    ) -> ClassificationResult:
        active_key = api_key or self.api_key
        active_model = model_name or self.MODEL
        if active_model:
            self.MODEL = active_model

        if active_key != self.api_key or active_model != self.llm.model_name:
            active_llm = self._build_llm(active_key, active_model)
            active_chain = self.prompt | active_llm.with_structured_output(ClassificationResult)
        else:
            active_chain = self.chain

        article_text = (record.get("article_text") or record.get("content") or "")[:4500]
        result: ClassificationResult = active_chain.invoke({
            "chapters": self._chapter_text(),
            "title": record.get("title", ""),
            "article_text": article_text,
        })
        if result.classified_at is None:
            result.classified_at = datetime.now(timezone.utc)
        return result


class PIBClassificationPipeline:
    """Classify unprocessed PIB articles using Google Gemini API and route by relevance & borderline status."""

    def __init__(self):
        self.storage = MinIOStorage()
        self.classifier = GeminiClassifierAdapter()
        self._keys = _get_gemini_keys()
        self._key_idx = 0

    def _next_gemini_key(self) -> str:
        """Rotates across configured Gemini API keys via round-robin."""
        if self._keys:
            key = self._keys[self._key_idx % len(self._keys)]
            self._key_idx = (self._key_idx + 1) % len(self._keys)
            print(f"[ROUND-ROBIN] Dispatched Gemini Key: ...{key[-6:]}")
            return key
        pooled = get_available_key()
        if pooled:
            return pooled
        raise RuntimeError("No GEMINI_API_KEY or GOOGLE_API_KEY found in environment.")

    def _classify_with_gemini_rotation(self, record: dict) -> ClassificationResult:
        last_err = None
        for model_name in GEMINI_CLASSIFIER_MODELS:
            for _ in range(max(1, len(self._keys) or 1)):
                api_key = self._next_gemini_key()
                try:
                    self.classifier.MODEL = model_name
                    return self.classifier.classify(record, api_key=api_key, model_name=model_name)
                except Exception as exc:
                    last_err = exc
                    err_s = str(exc).lower()
                    if "429" in err_s or "quota" in err_s or "resource_exhausted" in err_s:
                        try:
                            mark_key_rate_limited(api_key, cooldown_seconds=60)
                        except Exception:
                            pass
                        continue
                    if (
                        "503" in err_s
                        or "502" in err_s
                        or "504" in err_s
                        or "500" in err_s
                        or "unavailable" in err_s
                        or "overloaded" in err_s
                        or "high demand" in err_s
                        or "lengthfinishreasonerror" in err_s
                        or "length limit" in err_s
                    ):
                        print(
                            f" -> [MODEL FALLBACK] Transient/capacity/length issue on model "
                            f"'{model_name}' with key ...{api_key[-6:]}; trying next candidate..."
                        )
                        time.sleep(2.0)
                        break
                    if "not found" in err_s or "invalid" in err_s or "deprecated" in err_s:
                        break
                    raise exc
        if last_err is not None:
            raise last_err
        raise RuntimeError("Gemini classification failed.")

    @staticmethod
    def _has_borderline_keyword_signal(record: Dict[str, Any]) -> bool:
        haystack = f"{record.get('title', '')} {(record.get('article_text') or record.get('content') or '')[:1500]}".lower()
        return any(
            re.search(rf"\b{re.escape(kw)}\b", haystack)
            for kw in BORDERLINE_KEYWORDS
        )

    def _is_borderline(self, record: Dict[str, Any], result: ClassificationResult) -> bool:
        if result.confidence < BORDERLINE_CONFIDENCE_THRESHOLD:
            return True
        if not result.relevant and self._has_borderline_keyword_signal(record):
            return True
        return False

    def _classification_object(self, prid):
        return f"pib/classifications/{prid}.json"

    def _review_object(self, prid):
        return f"pib/review/{prid}.json"

    def _upload_review_item(self, prid: str, record: Dict[str, Any], classification: Dict[str, Any]) -> str:
        object_name = self._review_object(prid)
        if hasattr(self.storage, "upload_review_article"):
            self.storage.upload_review_article(record, classification)
            return object_name

        payload = {
            "english_prid": prid,
            "classification": classification,
            "record": record,
        }
        raw_bytes = json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8")
        bucket = getattr(self.storage, "bucket", None) or getattr(self.storage, "bucket_name", None)
        client = getattr(self.storage, "client", None) or getattr(self.storage, "s3", None)
        if client is not None and bucket:
            client.put_object(
                bucket,
                object_name,
                io.BytesIO(raw_bytes),
                length=len(raw_bytes),
                content_type="application/json",
            )
        return object_name

    def _build_classification(self, record, result, raw_object, needs_review: bool):
        return {
            "english_prid": record["english_prid"],
            "raw_object": raw_object,
            "relevant": result.relevant,
            "needs_review": needs_review,
            "chapter_number": result.chapter_number,
            "topic": result.topic,
            "subtopic": result.subtopic,
            "reason": result.reason,
            "confidence": result.confidence,
            "model": getattr(self.classifier, "MODEL", GEMINI_CLASSIFIER_MODELS[0]),
            "provider": getattr(self.classifier, "PROVIDER", "gemini"),
            "classified_at": result.classified_at.isoformat(),
        }

    def process_one(self, raw_object):
        """Process one raw PIB object without reclassifying an existing PRID."""
        record = self.storage.get_json(raw_object)
        prid = record["english_prid"]
        title = record.get("title", "No Title")

        classification_object = self._classification_object(prid)

        print(f"\n--------------------------------------------------")
        print(f"Processing Article PRID: {prid}")
        print(f"Title: {title[:75]}...")

        if self.storage.object_exists(classification_object):
            classification = self.storage.get_json(classification_object)
            print(f" [SKIP LLM] Already classified. Found existing file at: '{classification_object}'")

            classified_object_path = None
            review_object_path = None

            if classification.get("needs_review"):
                review_object_path = self._upload_review_item(prid, record, classification)
                print(f" -> Folder [REVIEW]: '{review_object_path}' (Borderline — held for manual review)")
            elif classification.get("relevant"):
                chapter_number = classification.get("chapter_number")
                chapter_name = LAXMIKANTH_8TH_EDITION.get(chapter_number, "Unknown_Chapter")

                classified_object_path, created = (
                    self.storage.upload_classified_article(
                        record,
                        classification,
                        chapter_name,
                    )
                )
                action_msg = "Materialized (repaired missing file)" if created else "Already present"
                print(f" -> Folder [CLASSIFIED]: pib/classified/{chapter_name}/{prid}.json [{action_msg}]")
            else:
                print(f" -> Folder [CLASSIFICATIONS ONLY]: Article marked NOT relevant. Raw file preserved in pib/raw/.")

            return {
                "prid": prid,
                "status": "already_classified",
                "relevant": classification.get("relevant"),
                "needs_review": bool(classification.get("needs_review")),
                "classification_object": classification_object,
                "classified_object": classified_object_path,
                "review_object": review_object_path,
            }

        print(f" -> Calling Google Gemini LLM...")
        result = self._classify_with_gemini_rotation(record)
        needs_review = self._is_borderline(record, result)

        classification = self._build_classification(
            record,
            result,
            raw_object,
            needs_review=needs_review,
        )

        classification_object, _ = self.storage.upload_classification(
            prid,
            classification,
        )
        print(f" -> Folder [CLASSIFICATIONS]: Saved output to '{classification_object}'")

        classified_object = None
        review_object = None

        if needs_review:
            review_object = self._upload_review_item(prid, record, classification)
            print(
                f" -> Folder [REVIEW]: Routed borderline article to '{review_object}' "
                f"(held out of pib/classified/ for manual decision)."
            )
        elif result.relevant:
            chapter_name = LAXMIKANTH_8TH_EDITION.get(result.chapter_number, "Unknown_Chapter")
            classified_object, _ = self.storage.upload_classified_article(
                record,
                classification,
                chapter_name,
            )
            print(f" -> Folder [CLASSIFIED]: Materialized relevant article into 'pib/classified/{chapter_name}/{prid}.json'")
        else:
            print(f" -> Status: Article is NOT relevant to Indian Polity. Raw file preserved in pib/raw/.")

        print(
            f"   [Details] Relevant: {result.relevant} | NeedsReview: {needs_review} | "
            f"Chapter: {result.chapter_number} | Topic: {result.topic} | Confidence: {result.confidence}"
        )

        return {
            "prid": prid,
            "status": "classified",
            "relevant": result.relevant,
            "needs_review": needs_review,
            "classification_object": classification_object,
            "classified_object": classified_object,
            "review_object": review_object,
        }

    def process_all(
        self,
        limit=None,
        chunk_size: int = 15,
        delay_between_chunks_sec: int = 60,
        delay_between_calls_sec: float = 30,
    ):
        """Process raw PIB articles in controlled batches with detailed terminal logs."""
        processed = 0
        skipped = 0
        newly_classified = 0
        review_routed = 0
        failed = 0
        current_chunk_count = 0

        objects_list = list(self.storage.list_objects("pib/raw/"))
        print(f"Found {len(objects_list)} total raw articles in MinIO storage.")

        for obj in objects_list:
            if limit is not None and newly_classified >= limit:
                print(f"\nReached processing limit of {limit} newly classified articles. Stopping.")
                break

            try:
                result = self.process_one(obj.object_name)
            except Exception as exc:
                processed += 1
                failed += 1
                print(f"[ERROR] Failed classifying '{obj.object_name}': {exc}")
                time.sleep(delay_between_calls_sec)
                continue

            processed += 1

            if result["status"] == "already_classified":
                skipped += 1
            else:
                newly_classified += 1
                if result.get("needs_review"):
                    review_routed += 1
                current_chunk_count += 1

                if current_chunk_count >= chunk_size:
                    if limit is not None and newly_classified >= limit:
                        break
                    print(f"\n==================================================")
                    print(f" [RATE-LIMIT PACING] Completed chunk of {chunk_size} newly classified articles.")
                    print(f" Pausing for {delay_between_chunks_sec} seconds to reset rolling rate window...")
                    print(f"==================================================\n")
                    time.sleep(delay_between_chunks_sec)
                    current_chunk_count = 0
                else:
                    time.sleep(delay_between_calls_sec)

        print(f"\n==================================================")
        print(f" PIPELINE EXECUTION SUMMARY")
        print(f" Total Checked: {processed}")
        print(f" Skipped (Already in MinIO): {skipped}")
        print(f" Newly Processed via LLM: {newly_classified}")
        print(f" Routed to Review (pib/review/): {review_routed}")
        print(f" Failed: {failed}")
        print(f"==================================================")

        return {
            "processed": processed,
            "skipped": skipped,
            "newly_classified": newly_classified,
            "review_routed": review_routed,
            "failed": failed,
        }


if __name__ == "__main__":
    pipeline = PIBClassificationPipeline()
    pipeline.process_all()