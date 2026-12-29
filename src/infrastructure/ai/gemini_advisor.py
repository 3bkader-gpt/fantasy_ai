import logging
import time
from typing import List, Dict, Any, Optional
import requests

from ...domain.interfaces.ai_advisor import IAIAdvisor
from ...domain.models.player import Player
from ...domain.models.transfer import Transfer
from ...domain.models.squad import LineupSelection
from ...config import config

from .rate_limiter import GeminiRateLimiter

logger = logging.getLogger("GeminiAdvisor")


class GeminiAdvisor(IAIAdvisor):
    """Provides tactical reasoning and generates Arabic manager briefings using Google Gemini."""

    TRANSIENT_STATUS_CODES = {429, 500, 502, 503, 504}

    def __init__(self, api_key: str = config.gemini_api_key, primary_model: str = config.gemini_model):
        self.api_key = api_key
        # Order fallback models from newest to most resilient lite fallbacks
        models = [
            primary_model,
            "gemini-3.8-flash",
            "gemini-3.7-flash",
            "gemini-3.6-flash",
            "gemini-3.5-flash",
            "gemini-3.5-flash-lite",
            "gemini-3.1-flash-lite",
            "gemini-flash-lite-latest",
        ]
        self.models = [m for m in dict.fromkeys(models) if m]
        self.rate_limiter = GeminiRateLimiter()

    def _call_gemini(self, prompt: str, system_instruction: str) -> str:
        if not self.api_key:
            return "⚠️ لم يتم ضبط GEMINI_API_KEY في ملف .env. تم تخطي تقرير الذكاء الاصطناعي."

        payload = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.3, "maxOutputTokens": 8192}
        }
        if system_instruction:
            payload["systemInstruction"] = {"parts": [{"text": system_instruction}]}

        errors: List[str] = []
        for model in self.models:
            if not self.rate_limiter.can_call(model):
                logger.info(f"Skipping model {model} due to rate limits quota.")
                continue

            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={self.api_key}"
            for attempt in range(2):
                try:
                    res = requests.post(url, json=payload, headers={"Content-Type": "application/json"}, timeout=15)
                    if res.status_code == 200:
                        data = res.json()
                        candidates = data.get("candidates", [])
                        if candidates:
                            usage = data.get("usageMetadata", {})
                            tokens = usage.get("totalTokenCount", 0)
                            self.rate_limiter.record_call(model, total_tokens=tokens)
                            logger.info(f"Logged Gemini usage for {model}: {tokens} tokens. Quota updated.")
                            return candidates[0]["content"]["parts"][0]["text"]
                    if res.status_code in self.TRANSIENT_STATUS_CODES and attempt == 0:
                        logger.warning(f"Gemini model {model} returned transient HTTP {res.status_code}. Retrying in 1.5s...")
                        time.sleep(1.5)
                        continue
                    err = f"Model {model} returned {res.status_code}: {res.text[:120]}"
                    errors.append(err)
                    break
                except Exception as e:
                    if attempt == 0:
                        logger.warning(f"Gemini model {model} transient error: {e}. Retrying in 1.5s...")
                        time.sleep(1.5)
                        continue
                    err = f"{model} error: {e}"
                    errors.append(err)
                    logger.warning(err)
                    break

        summary = " | ".join(errors[-3:]) if errors else "No eligible models available"
        return f"⚠️ تعذر الاتصال بـ Gemini API: {summary}"

    def generate_briefing(
        self,
        gw: int,
        deadline: Optional[str],
        current_squad: List[Player],
        recommended_transfers: List[Transfer],
        lineup: LineupSelection,
        points_gain: float,
        hits_cost: int,
        bank: float,
        rank: Optional[int] = None,
        chips_available: Optional[Dict[str, int]] = None,
        chip_recommendation: Optional[Dict[str, Any]] = None,
        market_trends: Optional[List[Player]] = None,
        leagues: Optional[List[Dict[str, Any]]] = None,
        gold_rules: Optional[List[Dict[str, Any]]] = None
    ) -> str:
        posture = (
            f"DEFENSIVE - تأمين الترتيب ({rank:,})" if rank and rank < 50000 else
            f"AGGRESSIVE - هجومي تعويضي ({rank:,})" if rank and rank > 500000 else
            f"BALANCED - متوازن ({rank:,})" if rank else "BALANCED - متوازن لتعظيم النقاط"
        )

        system_instruction = (
            "أنت الخبير والمدير الفني الأعلى كفاءة لفريق فانتازي الدوري الإنجليزي (Elite Autonomous FPL AI Manager).\n"
            "تعتمد على البرمجة الرياضية (MILP) ونموذج النقاط المتوقعة متعدد الجولات (Multi-Horizon xP + FDR + Opta xGI + GK Saves/90).\n"
            "مبادئك الصارمة:\n"
            "1. الانضباط التام في التبديلات: حماية النقاط من نزيف السوالب (Hits)؛ لا يُقبل أي سالب (-4) إلا لإصابة لاعب أساسي أو مكسب رياضي ضخم ومؤكد على أفق 3 جولات، ويُمنع التبديل العرضي داخل نفس النادي.\n"
            "2. الكابتن بالبيانات لا بالعاطفة: أولوية للمهاجمين والأجنحة أصحاب أعلى xP و xGI/90، خصوصاً عند اجتماع الأرض مع مواجهة سهلة (Home + FDR <= 2).\n"
            "3. استغلال الخواص الذكي (Use-It-Or-Lose-It): عدم إضاعة خواص النصف الأول قبل GW19 أو النصف الثاني قبل GW38.\n"
            "4. الدقة التامة في الوقائع: التزم حرفياً بأسماء الفرق والمواجهات المذكورة في البيانات ولا تخترع أي خصم أو إحصائية.\n"
            "أسلوبك حاسم، تحليلي، مختصر ومباشر باللغة العربية الفصحى الأنيقة."
        )

        transfers_desc = []
        if recommended_transfers:
            for t in recommended_transfers:
                p_out, p_in = t.player_out, t.player_in
                transfers_desc.append(
                    f"- 🔴 بيع: {p_out.name} ({p_out.position} - {p_out.team_short}) [xP: {p_out.xp:.1f}] ──► "
                    f"🟢 شراء: {p_in.name} ({p_in.position} - {p_in.team_short}) [xP: {p_in.xp:.1f} | جدول: {p_in.horizon_fixtures} | £{p_in.cost}m]"
                )
        else:
            transfers_desc.append("لا توجد تبديلات مطلوبة لهذه الجولة (الحفاظ على التشكيلة وترحيل التبديل المجاني).")

        flagged = [p for p in current_squad if not p.is_available]
        injuries_desc = [f"- ⚠️ {p.name} ({p.team_short}): الحالة '{p.status}' - {p.news or 'لا تفاصيل'}" for p in flagged]

        chips_str = ""
        if chips_available:
            avail = [f"{k}: {v}" for k, v in chips_available.items() if v > 0]
            chips_str = f"الخواص المتاحة: {', '.join(avail) if avail else 'مستهلكة بالكامل'}\n"
        if chip_recommendation and chip_recommendation.get("chip_recommendations"):
            recs = [f"- خاصية {r['chip']}: {r['reason']} (الثقة: {r['confidence']})" for r in chip_recommendation["chip_recommendations"]]
            chips_str += "توصيات الخواص:\n" + "\n".join(recs)
        else:
            chips_str += "توصية الخواص: الاحتفاظ بها للجولات المزدوجة (DGW)."

        market_str = ""
        if market_trends:
            diffs = [p.name for p in market_trends if p.is_differential][:3]
            flops = [p.name for p in market_trends if p.is_flop_risk][:3]
            if diffs: market_str += f"- Differentials واعدة: {', '.join(diffs)}\n"
            if flops: market_str += f"- مخاطر Flop تجنبها أو بادر ببيعها: {', '.join(flops)}\n"

        gold_rules_str = ""
        if gold_rules:
            rules_formatted = []
            for r in gold_rules:
                cat = r.get("category", "").upper()
                text = r.get("rule_text", "")
                conf = r.get("confidence", 0.0)
                rules_formatted.append(f"  • [{cat}] {text} (نسبة الثقة: {conf*100:.0f}%)")
            gold_rules_str = "\n".join(rules_formatted)

        prompt = f"""
تحليل خطة الجولة رقم {gw}:
- استراتيجية الترتيب: {posture} | الديدلاين: {deadline or 'قريباً'}
- الرصيد: £{bank:.1f}m | تكلفة التبديلات: -{hits_cost} نقطة | صافي الزيادة المتوقعة: +{points_gain:.2f} نقطة

القواعد الذهبية المستخرجة من محرك الـ Hindsight التاريخي:
{gold_rules_str or 'لا توجد قواعد تاريخية محملة.'}

قرارات التبديل:
{chr(10).join(transfers_desc)}

تقرير الغيابات:
{chr(10).join(injuries_desc) if injuries_desc else 'لا توجد غيابات مقلقة.'}

شارة القيادة:
- الكابتن (C): {lineup.captain.name} (فريقه: {lineup.captain.team_short} | خصمه: {lineup.captain.next_fixture}) - xP: {lineup.captain.xp:.1f}
- النائب (VC): {lineup.vice_captain.name} (فريقه: {lineup.vice_captain.team_short} | خصمه: {lineup.vice_captain.next_fixture}) - xP: {lineup.vice_captain.xp:.1f}

التشكيل الأساسي ({lineup.formation}):
{', '.join([f"{p.name} ({p.team_short} vs {p.next_fixture}, xP:{p.xp:.1f})" for p in lineup.starting_xi])}

استراتيجية الخواص:
{chips_str}

رادار السوق:
{market_str or 'السوق مستقر.'}

المطلوب:
اكتب تقريراً تكتيكياً مركّزاً، دقيقاً، ومقنعاً باللغة العربية يشمل:
1. التكتيك المعتمد وموقف الترتيب (بإيجاز).
2. التحليل الرياضي والتكتيكي للتبديلات (تبرير البيع والشراء على أفق 3 جولات، ولماذا التزمنا بالانضباط وتجنب السوالب غير المبررة).
3. مبررات شارة القيادة (C) والنائب (VC) استناداً إلى الـ xP والمواجهة الفعلية (الأرض/الـ FDR) المذكورة أعلاه بدقة.
4. نصيحة استراتيجية الخواص (مع مراعاة مواعيد انتهاء خواص النصف عند GW19/GW38) وإدارة ميزانية الفريق.

قواعد الصياغة الإلزامية:
- التزم حرفياً ببيانات الفريق والخصم لكل لاعب كما وردت أعلاه (لا تخلط بين نادي اللاعب ونادي الخصم).
- كن دقيقاً وحاسماً ومختصراً دون حشو أو تكرار، واختم بفقرة "الخلاصة التنفيذية" مكتملة.
"""
        return self._call_gemini(prompt, system_instruction)
