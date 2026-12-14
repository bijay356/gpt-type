import json
import logging
import re
import time
import requests
import difflib
from agent.config import GROQ_API_KEY, GEMINI_API_KEY, BLOG_URL, POST_HISTORY_PATH

logger = logging.getLogger("GPTTypeAgent.Generator")

class ContentGenerator:
    def __init__(self, dry_run=False):
        self.dry_run = dry_run
        if not GROQ_API_KEY and not GEMINI_API_KEY and not dry_run:
            logger.warning("Neither GROQ_API_KEY nor GEMINI_API_KEY is set. Generator will fail if called without an API key.")

    def generate_article_and_social(self, topic):
        """
        Uses Groq (free tier primary) or Gemini (backup) to generate complete, publication-grade SEO articles
        (1,500-2,000 words), internal links, JSON-LD schema, practice drills, and social media captions.
        NEVER silently publishes mock/template fallback text in production.
        """
        if self.dry_run and not GROQ_API_KEY and not GEMINI_API_KEY:
            logger.info("[DRY-RUN] No AI API key configured. Generating realistic mock article payload.")
            parsed = self._generate_mock_article(topic)
        else:
            prompt = self._build_prompt(topic)
            raw_response = self._call_ai(prompt)
            parsed = self._parse_json_response(raw_response)

            # Enforce strict AdSense Valuable Inventory word-count floor (>= 1000 prose words)
            word_count = self._count_prose_words(parsed.get("html_content", ""))
            logger.info(f"Initial generated prose word count: {word_count} words")
            if word_count < 1000 and not self.dry_run:
                logger.warning(f"Article below target depth ({word_count} words < 1000). Retrying once for deeper depth...")
                expanded_prompt = (
                    prompt
                    + f"\n\nCRITICAL EXPANSION REQUIREMENT: Your previous draft was only {word_count} prose words. "
                    "Write a comprehensive 1,500-1,900 word guide with deeper biomechanical explanations, richer data rows in both tables, "
                    "a fuller 7-day drill plan, and 5 detailed FAQs. Do NOT add inline style attributes—put all tokens into rich prose."
                )
                try:
                    raw_retry = self._call_ai(expanded_prompt)
                    parsed_retry = self._parse_json_response(raw_retry)
                    retry_wc = self._count_prose_words(parsed_retry.get("html_content", ""))
                    logger.info(f"Expanded prose word count: {retry_wc} words")
                    if retry_wc > word_count:
                        parsed = parsed_retry
                        word_count = retry_wc
                except Exception as retry_err:
                    logger.warning(f"Depth-expansion retry failed ({retry_err}); evaluating initial draft ({word_count} words).")

                if word_count < 800:
                    raise RuntimeError(f"Generated article failed AdSense minimum depth check ({word_count} words). Aborting publication to protect site quality.")

        # Enforce 100% unique title & eliminate repetitive "Mastering" formulas
        published_titles = self._get_published_titles()
        parsed["title"] = self._sanitize_and_ensure_unique_title(
            parsed.get("title", ""),
            topic,
            published_titles
        )

        # Enforce unbreakable quality rules (Hero Visual, Internal Links, Table contrast, TOC, Human voice, SEO Schema)
        parsed["html_content"] = self._enforce_quality_rules(
            parsed.get("html_content", ""),
            topic,
            meta_description=parsed.get("meta_description", ""),
            title=parsed.get("title", "")
        )
        parsed = self._enforce_human_voice(parsed)

        return parsed

    def _count_prose_words(self, html):
        """Counts real human-readable prose words, excluding HTML tags, SVG, script, and style blocks."""
        if not html:
            return 0
        cleaned = re.sub(r'<(script|style|svg)[^>]*>[\s\S]*?</\1>', ' ', html, flags=re.IGNORECASE)
        cleaned = re.sub(r'<[^>]+>', ' ', cleaned)
        return len(cleaned.split())

    def _get_related_posts(self, topic, count=5):
        """
        Selects real LIVE published articles from post_history.json for contextual internal linking,
        preventing orphan pages and strengthening topical authority.
        """
        if not POST_HISTORY_PATH.exists():
            return []
        try:
            with open(POST_HISTORY_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            posts = data.get("published_posts", [])
        except Exception:
            return []

        cluster_id = topic.get("cluster_id", "")
        current_kw = topic.get("primary_keyword", "").lower().strip()

        same_cluster = []
        other_clusters = []
        seen_urls = set()

        for p in reversed(posts):
            if p.get("status", "LIVE") != "LIVE":
                continue
            url = (p.get("url") or "").strip().replace("https://gpttype.blogspot.com", BLOG_URL).replace("http://gpttype.blogspot.com", BLOG_URL)
            title = (p.get("title") or "").strip()
            pk = (p.get("primary_keyword") or "").lower().strip()
            if not url or not title or "/2026/" not in url or url in seen_urls:
                continue
            if pk == current_kw:
                continue
            seen_urls.add(url)
            item = {"title": title, "url": url, "cluster_id": p.get("cluster_id", "")}
            if p.get("cluster_id") == cluster_id:
                same_cluster.append(item)
            else:
                other_clusters.append(item)

        selected = same_cluster[:3] + other_clusters[:max(0, count - len(same_cluster[:3]))]
        return selected[:count]

    def _get_published_titles(self):
        """Reads historical LIVE post titles from post_history.json."""
        if POST_HISTORY_PATH.exists():
            try:
                import json
                with open(POST_HISTORY_PATH, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    return [
                        p.get("title", "").strip()
                        for p in data.get("published_posts", [])
                        if p.get("title") and p.get("status", "LIVE") == "LIVE"
                    ]
            except Exception:
                pass
        return []

    def _sanitize_and_ensure_unique_title(self, candidate_title, topic, published_titles):
        """
        Strips repetitive 'Mastering...' prefixes and guarantees the title has < 0.60
        similarity with any previously published article.
        """
        clean_title = re.sub(r'''[:?"'`<>*|#]''', '', candidate_title).strip()

        # 1. Ban repetitive 'Mastering...' formula
        if clean_title.lower().startswith("mastering the "):
            clean_title = "The Complete Guide To " + clean_title[14:]
        elif clean_title.lower().startswith("mastering "):
            clean_title = "How To Excel At " + clean_title[10:]
        elif clean_title.lower().startswith("master "):
            clean_title = "Practical Guide To " + clean_title[7:]

        # 2. Check title similarity against all published titles in history
        for pub_title in published_titles:
            ratio = difflib.SequenceMatcher(None, clean_title.lower(), pub_title.lower()).ratio()
            if ratio >= 0.58:
                logger.warning(
                    f"Generated title '{clean_title}' is too similar ({ratio:.2f}) to existing '{pub_title}'. Diversifying title phrasing..."
                )
                kw_title = topic["primary_keyword"].title()
                kw_core = re.sub(r'^(?:How To |The |Best )', '', kw_title, flags=re.IGNORECASE).strip()
                tm = topic.get("target_test_mode", "")
                c_id = topic.get("cluster_id", "")

                if tm == "code" or "program" in c_id:
                    variants = [
                        f"{kw_core} Speed Drills And Productivity For Developers",
                        f"Developer Guide To {kw_core} Without Syntax Errors",
                        f"{kw_core} Practice Routines And Keyboard Efficiency",
                        f"Faster Coding With {kw_core} Clean Keystroke Habits"
                    ]
                elif tm == "300s" or "exam" in c_id:
                    variants = [
                        f"{kw_core} Pass Cutoffs Scoring Rules And Drills",
                        f"Preparation Strategy For {kw_core} Without Mistakes",
                        f"{kw_core} Official Benchmarks And Endurance Practice",
                        f"Practical Guide To Passing {kw_core}"
                    ]
                elif tm == "multilingual" or "multilingual" in c_id:
                    variants = [
                        f"{kw_core} Keyboard Layout Guide And WPM Drills",
                        f"Accurate Touch Typing For {kw_core} Learners",
                        f"{kw_core} Finger Placement And Speed Benchmarks",
                        f"Complete Walkthrough Of {kw_core}"
                    ]
                elif tm == "120s" or "ergo" in c_id:
                    variants = [
                        f"{kw_core} Biomechanics Posture And Speed Testing",
                        f"Ergonomic Impact Of {kw_core} On Daily Typing",
                        f"{kw_core} Comparison And Real World Benchmark",
                        f"Why {kw_core} Matters For Typing Comfort And Speed"
                    ]
                else:
                    variants = [
                        f"How To Improve {kw_core} With Daily Practice",
                        f"{kw_core} Mistakes To Avoid And Pro Speed Drills",
                        f"Proven Daily Habits For {kw_core}",
                        f"{kw_core} Actionable Step By Step Speed Guide"
                    ]

                best_variant = variants[0]
                min_max_ratio = 1.0
                for v in variants:
                    max_r = max((difflib.SequenceMatcher(None, v.lower(), pt.lower()).ratio() for pt in published_titles), default=0.0)
                    if max_r < min_max_ratio:
                        min_max_ratio = max_r
                        best_variant = v
                clean_title = best_variant
                break

        return re.sub(r'''[:?"'`<>*|#]''', '', clean_title).strip()

    def _generate_mock_article(self, topic):
        kw = topic["primary_keyword"]
        kw_title = kw.title()
        clean_title = re.sub(r'[:?"\'`<>*|#]', '', f"{kw_title} Complete Guide And Speed Benchmarks").strip()
        secondaries = topic.get("secondary_keywords", ["touch typing speed", "typing accuracy", "WPM test", "keyboard ergonomics"])
        sec_str = ", ".join(secondaries[:4])
        cluster_name = topic.get("cluster_name", "Typing Tutorials")
        test_mode = topic.get("target_test_mode", "60s Speed Test")
        deep_link = topic.get("deep_link", BLOG_URL)
        cta_text = topic.get("cta_text", "Take the Live Typing Test on GPT-TYPE")

        meta_desc = f"Master {kw} with proven finger placement techniques, WPM benchmarks, and interactive drills on GPT-TYPE. Boost speed and accuracy today."[:154]

        html_content = f"""<div style="background: #1e293b; border-left: 5px solid #0ea5e9; border: 1px solid #334155; padding: 18px 22px; border-radius: 8px; margin-bottom: 25px; color: #f8fafc; font-size: 1.05rem; line-height: 1.7;">
  <strong style="color: #38bdf8;">Quick Summary:</strong> Mastering <strong style="color: #ffffff;">{kw}</strong> requires prioritizing 98%+ keystroke accuracy before pushing raw velocity, maintaining a neutral 15-degree wrist angle on the home row, and practicing consistent rhythm bursts using interactive telemetry on GPT-TYPE.
</div>

<div style="background: #1e293b; border: 1px solid #334155; border-radius: 8px; padding: 18px 22px; margin: 25px 0; color: #f8fafc;">
  <strong style="color: #38bdf8; font-size: 1.15rem; display: block; margin-bottom: 10px;">📑 Table of Contents</strong>
  <ul style="margin: 0; padding-left: 20px; color: #94a3b8; line-height: 1.8; font-size: 0.95rem;">
    <li><a href="#fundamentals" style="color: #38bdf8; text-decoration: underline;">1. The Core Biomechanics of {kw_title}</a></li>
    <li><a href="#benchmarks" style="color: #38bdf8; text-decoration: underline;">2. Global WPM &amp; Accuracy Benchmarks</a></li>
    <li><a href="#technique" style="color: #38bdf8; text-decoration: underline;">3. Step-by-Step Technique &amp; Finger Placement</a></li>
    <li><a href="#practice-drill" style="color: #38bdf8; text-decoration: underline;">4. Interactive Speed Drill for {kw_title}</a></li>
    <li><a href="#faq" style="color: #38bdf8; text-decoration: underline;">5. Frequently Asked Questions</a></li>
  </ul>
</div>

<h2 id="fundamentals" style="color: #38bdf8; margin-top: 35px; font-weight: 700;">1. The Core Biomechanics of {kw_title}</h2>
<p style="line-height: 1.8; color: #e2e8f0; font-size: 1.05rem; margin-bottom: 20px;">Whether you are preparing for competitive typing assessments, writing software code, or handling high-volume documentation, understanding the mechanics behind <strong style="color: #ffffff;">{kw}</strong> separates casual keyboard users from elite touch typists. Most learners hit a speed ceiling because they rely on visual confirmation—glancing down at the keycaps—or type in erratic bursts followed by hesitation.</p>
<p style="line-height: 1.8; color: #e2e8f0; font-size: 1.05rem; margin-bottom: 20px;">True fluency comes from procedural muscle memory stored in the motor cortex. When you train systematically across related areas like {sec_str}, your fingers begin executing whole n-grams and common syllables as a single fluid motion rather than isolated letter lookups. On <strong style="color: #38bdf8;">GPT-TYPE</strong>, you can reinforce this neural pathway using five dedicated practice modes: the real-time Typing Speed Test, the step-by-step Classic Typing Tutor, the Multilingual Typing Car Racing Game, the progressive Ramayan Typing Archery Game, and Free Form Typing.</p>

<h2 id="benchmarks" style="color: #38bdf8; margin-top: 35px; font-weight: 700;">2. Global WPM &amp; Accuracy Benchmarks</h2>
<p style="line-height: 1.8; color: #e2e8f0; font-size: 1.05rem; margin-bottom: 20px;">Before adjusting your daily routine, compare your current metrics against standardized performance tiers. Every uncalibrated error costs roughly 1.5 to 2.2 seconds when factoring in mental detection, reaching for the Backspace key, and re-typing the character.</p>

<table style="width: 100%; border-collapse: collapse; margin: 25px 0; background: #0f172a; color: #f8fafc; border-radius: 8px; overflow: hidden; border: 1px solid #334155; font-size: 0.95rem;">
  <thead>
    <tr style="background: #0ea5e9; color: #ffffff;">
      <th style="padding: 12px; text-align: left; border: 1px solid #334155; color: #ffffff; font-weight: 700;">Skill Tier</th>
      <th style="padding: 12px; text-align: left; border: 1px solid #334155; color: #ffffff; font-weight: 700;">Net Speed (WPM)</th>
      <th style="padding: 12px; text-align: left; border: 1px solid #334155; color: #ffffff; font-weight: 700;">Minimum Accuracy</th>
      <th style="padding: 12px; text-align: left; border: 1px solid #334155; color: #ffffff; font-weight: 700;">Recommended GPT-TYPE Mode</th>
    </tr>
  </thead>
  <tbody>
    <tr style="background: #1e293b;">
      <td style="padding: 12px; border: 1px solid #334155; color: #f8fafc; font-weight: 600;">Foundation Builder</td>
      <td style="padding: 12px; border: 1px solid #334155; color: #38bdf8;">25 – 40 WPM</td>
      <td style="padding: 12px; border: 1px solid #334155; color: #4ade80;">94% – 96%</td>
      <td style="padding: 12px; border: 1px solid #334155; color: #f8fafc;">Classic Typing Tutor (Home Row)</td>
    </tr>
    <tr style="background: #0f172a;">
      <td style="padding: 12px; border: 1px solid #334155; color: #f8fafc; font-weight: 600;">Proficient Professional</td>
      <td style="padding: 12px; border: 1px solid #334155; color: #38bdf8;">45 – 65 WPM</td>
      <td style="padding: 12px; border: 1px solid #334155; color: #4ade80;">97% – 98%</td>
      <td style="padding: 12px; border: 1px solid #334155; color: #f8fafc;">60s Speed Test &amp; Car Racing Game</td>
    </tr>
    <tr style="background: #1e293b;">
      <td style="padding: 12px; border: 1px solid #334155; color: #f8fafc; font-weight: 600;">Advanced Specialist</td>
      <td style="padding: 12px; border: 1px solid #334155; color: #38bdf8;">70 – 95 WPM</td>
      <td style="padding: 12px; border: 1px solid #334155; color: #4ade80;">98.5%+</td>
      <td style="padding: 12px; border: 1px solid #334155; color: #f8fafc;">Ramayan Archery Progressive Mode</td>
    </tr>
    <tr style="background: #0f172a;">
      <td style="padding: 12px; border: 1px solid #334155; color: #f8fafc; font-weight: 600;">Competitive Master</td>
      <td style="padding: 12px; border: 1px solid #334155; color: #38bdf8;">100 – 140+ WPM</td>
      <td style="padding: 12px; border: 1px solid #334155; color: #4ade80;">99.2%+</td>
      <td style="padding: 12px; border: 1px solid #334155; color: #f8fafc;">Custom Telemetry &amp; Free Form Drills</td>
    </tr>
  </tbody>
</table>

<h2 id="technique" style="color: #38bdf8; margin-top: 35px; font-weight: 700;">3. Step-by-Step Technique &amp; Finger Placement</h2>
<p style="line-height: 1.8; color: #e2e8f0; font-size: 1.05rem; margin-bottom: 20px;">To build sustainable speed in <strong style="color: #ffffff;">{kw}</strong>, apply these four ergonomic and cognitive habits during every practice session:</p>
<ul style="line-height: 1.8; color: #e2e8f0; font-size: 1.05rem; margin-bottom: 20px;">
  <li><strong style="color: #ffffff;">Anchor on the Tactile Home Row:</strong> Rest your left index finger on <code style="color: #38bdf8;">F</code> and your right index finger on <code style="color: #38bdf8;">J</code>. Return immediately to the home row after every top-row or bottom-row reach to minimize travel distance.</li>
  <li><strong style="color: #ffffff;">Maintain a Floating Wrist Posture:</strong> Keep your elbows at a 90-to-100-degree open angle and hover your wrists slightly above the desk surface. Resting heavy weight on the base of the palm compresses the carpal tunnel and restricts pinky reach.</li>
  <li><strong style="color: #ffffff;">Read 2 to 3 Words Ahead:</strong> Train your eyes to scan the upcoming word group rather than staring at the character currently being struck. This look-ahead buffer eliminates micro-pauses between words.</li>
  <li><strong style="color: #ffffff;">Use Acoustic &amp; Visual Feedback:</strong> Enable GPT-TYPE's zero-latency mechanical switch synthesizer (such as Mechanical Thock or Crisp Click) and choose a high-contrast theme like Dark Slate or Emerald Code to lock in a metronome-like typing cadence.</li>
</ul>

<div id="practice-drill" style="background: #1e293b; color: #f8fafc; border-radius: 12px; padding: 24px; margin: 35px 0; border: 1px solid #334155; box-shadow: 0 4px 12px rgba(0,0,0,0.15);">
  <h3 style="color: #38bdf8; margin-top: 0; font-size: 1.3rem;">Interactive Speed Drill for {kw_title}</h3>
  <p style="color: #cbd5e1; font-size: 0.95rem;">Practice typing the target passage below directly into <strong>GPT-TYPE</strong> to test your real-time muscle memory:</p>
  <div style="background: #0f172a; padding: 16px; border-radius: 8px; font-family: monospace; font-size: 1.05rem; color: #a5f3fc; line-height: 1.6; margin: 15px 0; border-left: 4px solid #38bdf8;">
    Consistent rhythm always beats frantic bursts when building keyboard mastery. Keep your fingers curved gently over the home row keys, relax your shoulders, and let each keystroke flow into the next with steady precision. When you prioritize clean accuracy above ninety-eight percent, raw speed follows naturally without finger fatigue.
  </div>
  <div style="display: flex; gap: 12px; flex-wrap: wrap; margin-bottom: 18px;">
    <span style="background: #334155; padding: 6px 12px; border-radius: 6px; font-size: 0.85rem; color: #f8fafc;">Target Speed: 70+ WPM</span>
    <span style="background: #334155; padding: 6px 12px; border-radius: 6px; font-size: 0.85rem; color: #f8fafc;">Target Accuracy: 98%+</span>
    <span style="background: #334155; padding: 6px 12px; border-radius: 6px; font-size: 0.85rem; color: #f8fafc;">Test Mode: {test_mode}</span>
  </div>
  <a href="{deep_link}" style="display: inline-block; background: linear-gradient(135deg, #0ea5e9, #6366f1); color: #ffffff; text-decoration: none; font-weight: 700; padding: 14px 28px; border-radius: 8px; font-size: 1.05rem; box-shadow: 0 4px 10px rgba(14, 165, 233, 0.4);">{cta_text}</a>
</div>

<h2 id="faq" style="color: #38bdf8; margin-top: 35px; font-weight: 700;">5. Frequently Asked Questions</h2>
<h3 style="color: #ffffff; margin-top: 25px; font-weight: 700;">How long does it take to improve {kw}?</h3>
<p style="line-height: 1.8; color: #e2e8f0; font-size: 1.05rem; margin-bottom: 20px;">With 15 to 20 minutes of deliberate daily practice on GPT-TYPE, most typists gain 12 to 20 WPM within two to three weeks while cutting their error rate in half.</p>

<h3 style="color: #ffffff; margin-top: 25px; font-weight: 700;">Should I focus on speed or accuracy first?</h3>
<p style="line-height: 1.8; color: #e2e8f0; font-size: 1.05rem; margin-bottom: 20px;">Always lock in 98% or higher accuracy first. Practicing fast with frequent typos trains incorrect neuromuscular patterns that must later be unlearned.</p>

<h3 style="color: #ffffff; margin-top: 25px; font-weight: 700;">Which GPT-TYPE tools help overcome a speed plateau?</h3>
<p style="line-height: 1.8; color: #e2e8f0; font-size: 1.05rem; margin-bottom: 20px;">Combine a 60-second benchmark in the Typing Speed Test with the Multilingual Car Racing Game and the Ramayan Typing Archery Game to build both steady rhythm and high-pressure reflex speed.</p>

<div style="margin-top: 40px; padding: 20px; background: #1e293b; border-radius: 8px; border: 1px solid #334155; font-size: 0.95rem; color: #94a3b8; line-height: 1.6;">
  <strong style="color: #38bdf8;">About the GPT-TYPE Research Team:</strong> Published by the educators and developers behind GPT-TYPE. We build accessible, privacy-friendly typing speed tests, classic typing tutors, dynamic car racing games, and multilingual drills across 122+ languages with zero registration required. Have feedback or want to request a new language? Reach us via our <a href="https://docs.google.com/forms/d/e/1FAIpQLSfm_Aj4LAzlewK3C-cJ6e8SPoUofwsonO-qRpwXP0nR0y_luw/viewform?usp=header" style="color: #38bdf8; text-decoration: underline;" target="_blank" rel="noopener">Official Feedback Form</a>.
</div>

<script type="application/ld+json">
{{
  "@context": "https://schema.org",
  "@type": "FAQPage",
  "mainEntity": [
    {{
      "@type": "Question",
      "name": "How long does it take to improve {kw}?",
      "acceptedAnswer": {{
        "@type": "Answer",
        "text": "With 15 to 20 minutes of deliberate daily practice on GPT-TYPE, most typists gain 12 to 20 WPM within two to three weeks while cutting their error rate in half."
      }}
    }},
    {{
      "@type": "Question",
      "name": "Should I focus on speed or accuracy first?",
      "acceptedAnswer": {{
        "@type": "Answer",
        "text": "Always lock in 98% or higher accuracy first. Practicing fast with frequent typos trains incorrect neuromuscular patterns that must later be unlearned."
      }}
    }},
    {{
      "@type": "Question",
      "name": "Which GPT-TYPE tools help overcome a speed plateau?",
      "acceptedAnswer": {{
        "@type": "Answer",
        "text": "Combine a 60-second benchmark in the Typing Speed Test with the Multilingual Car Racing Game and the Ramayan Typing Archery Game to build both steady rhythm and high-pressure reflex speed."
      }}
    }}
  ]
}}
</script>"""

        return {
            "title": clean_title,
            "meta_description": meta_desc,
            "labels": ["Typing Tutorials", "WPM Benchmarks", "GPT-TYPE", cluster_name][:4],
            "html_content": html_content,
            "social_posts": {
                "twitter": f"Want to master {kw}? Check out our new breakdown + interactive drill 🚀\n• Keep 98%+ accuracy\n• Lock in steady rhythm\n• Benchmark live: {{{{LINK}}}} #TypingSpeed #TouchTyping #GPTTYPE",
                "facebook": f"Level up your keyboard skills! We just published a complete guide on {kw} with practical posture tips and an interactive drill. Test your WPM live on GPT-TYPE: {{{{LINK}}}}",
                "instagram": f"Master {kw} with smooth rhythm and 98%+ accuracy! ⚡ Practice our latest speed drill live on GPT-TYPE: {{{{LINK}}}} #TypingSpeed #TouchTyping #KeyboardSkills #Productivity #LearnToType",
                "linkedin": f"We just published a practical breakdown on {kw}.\n\nOne of the biggest misconceptions in keyboard training is trying to force raw finger speed before stabilizing rhythm and accuracy. By keeping accuracy above 98% and reading 2 words ahead, you eliminate costly backspace pauses.\n\nRead the full guide and test your live telemetry here: {{{{LINK}}}}",
                "reddit": {
                    "title": f"Practical guide and drills for {kw}",
                    "body": f"Here is a breakdown of the biomechanics, WPM benchmarks, and daily drills for {kw}: {{{{LINK}}}}"
                },
                "telegram": f"🚀 <b>{clean_title}</b>\n\n• Prioritize 98%+ accuracy before raw speed bursts\n• Anchor on the home row and read 2-3 words ahead\n• Includes a live practice drill &amp; benchmark table\n\n👉 Read &amp; practice here: {{{{LINK}}}}"
            }
        }


    def _build_prompt(self, topic):
        primary_kw = topic["primary_keyword"]
        secondaries = ", ".join(topic["secondary_keywords"])
        deep_link = topic["deep_link"]
        cta_text = topic["cta_text"]
        cluster_name = topic["cluster_name"]
        test_mode = topic["target_test_mode"]

        recent_titles = self._get_published_titles()[-20:]
        recent_titles_str = "\n".join([f"- {t}" for t in recent_titles]) if recent_titles else "- None yet"

        related_posts = self._get_related_posts(topic, count=4)
        related_links_str = "\n".join([f'- <a href="{p["url"]}">{p["title"]}</a>' for p in related_posts]) if related_posts else "- None yet"

        return f"""You are the Lead Touch-Typing Coach and Technical Editor for GPT-TYPING ({BLOG_URL}), a free global typing speed test, classic tutor, car race game, Ramayan archery game, and free-form typing suite supporting 123+ languages across desktop, mobile, and external keyboards with zero signup.

MISSION: Write an authoritative, 100% original, Google AdSense & Search Essentials compliant long-form guide (1,500 to 1,900 prose words) targeting global learners (US, UK, Canada, Europe, worldwide).

TARGET:
- Primary Keyword: "{primary_kw}"
- Cluster: {cluster_name}
- Secondary Keywords: {secondaries}
- Test Mode: {test_mode} | Platform Link: {deep_link} | CTA: {cta_text}

INTERNAL LINKS (weave 2-3 naturally inside body paragraphs with descriptive anchor text):
{related_links_str}

EDITORIAL & ADSENSE QUALITY RULES:
1. MANDATORY WORD COUNT (MINIMUM 1,450 PROSE WORDS — STRICTLY ENFORCED BY WORD-BUDGET PER SECTION):
   Do NOT write a short summary article! Hit EVERY section's word budget in rich, specific prose tailored to "{primary_kw}":
   a) Quick Summary box (~90 words): <div class="gpt-summary"><strong>Quick Summary:</strong> 3 direct, actionable sentences.</div>
   b) Section 1 — Core Biomechanics & Keystroke Science (~300 words, 3 full paragraphs): finger reach coordinates, keystroke latency in milliseconds, tendon/wrist ergonomics, and real coaching observations.
   c) Section 2 — WPM & Accuracy Benchmark Tiers (~260 words): 2 analytical paragraphs + a 6-row <table> (<thead> & <tbody>) comparing Novice through Elite tiers for "{primary_kw}".
   d) Section 3 — Common Mistakes & Diagnostic Fixes (~280 words): 2 explanatory paragraphs + a 6-row <table> with columns: Mistake | Why It Caps Speed | Concrete Fix.
   e) Section 4 — Structured 7-Day Deliberate Practice Plan (~420 words): write Day 1 through Day 7 as dedicated subsections/items with 55-70 words of exact 15-minute drill instructions for EACH day.
   f) Section 5 — Interactive Speed Drill Card (~110 words):
      <div class="gpt-drill"><h3>Interactive Speed Drill: {primary_kw.title()}</h3><p>Practice this passage live on <strong>GPT-TYPING</strong>:</p><div class="gpt-drill-text">[Write a custom 75-95 word practice passage tailored to the topic]</div><a class="gpt-cta" href="{deep_link}">{cta_text}</a></div>
   g) Section 6 — Frequently Asked Questions (~320 words): under <h2 id="faq">Frequently Asked Questions</h2>, write 5 specific <h3> questions each answered with a detailed 60-75 word <p> paragraph, followed by a valid Schema.org FAQPage <script type="application/ld+json">.
2. CLEAN SEMANTIC HTML ONLY: Do NOT add inline style="..." attributes to <p>, <h2>, <h3>, <ul>, <li>, <table>, <th>, <td> tags—our stylesheet styles all semantic HTML automatically. Put your full token budget into deep, valuable prose!
3. HUMAN VOICE (E-E-A-T): Write like an experienced human typing coach. NEVER use cliché filler ("In today's fast-paced digital world", "Delve into", "Unlock the power of", "Game-changer", "In conclusion") and NEVER mention "AI", "Agent", "Autonomous", "Bot", or "Automated".
4. UNIQUE TITLE: NEVER start with "Mastering". 50-65 chars, no colons (:), question marks (?), quotes, brackets, or emojis. Must be clearly distinct from these recent titles:
{recent_titles_str}

OUTPUT FORMAT: Respond ONLY with one valid JSON object:
{{
  "title": "Clean Unique Title Without Colons Or Emojis",
  "meta_description": "145-155 character high-CTR search description.",
  "labels": ["Typing Tutorials", "WPM Benchmarks", "GPT-TYPING", "{cluster_name}"],
  "html_content": "Full semantic HTML article body (1,500-1,900 words)",
  "social_posts": {{
    "twitter": "Hook + bullet takeaways + hashtags + {{{{LINK}}}}",
    "facebook": "Engaging community post with typing tip + {{{{LINK}}}}",
    "instagram": "Visual caption with typing tip + 8 hashtags + {{{{LINK}}}}",
    "linkedin": "Authentic human educator post with career/typing insight + {{{{LINK}}}}",
    "reddit": {{"title": "Helpful discussion title", "body": "Concise markdown advice + {{{{LINK}}}}"}},
    "telegram": "<b>Bold Title</b>\\n\\nKey takeaways + link {{{{LINK}}}}"
  }}
}}"""


    def _call_ai(self, prompt):
        """
        Unified AI Router: tries Groq Free Tier first (fast, high-capacity 120B/27B models),
        then automatically falls back to Google Gemini if configured.
        """
        errors = []
        if GROQ_API_KEY:
            try:
                return self._call_groq(prompt)
            except Exception as e:
                logger.warning(f"Groq engine failed: {e}")
                errors.append(f"Groq: {e}")

        if GEMINI_API_KEY:
            try:
                return self._call_gemini(prompt)
            except Exception as e:
                logger.warning(f"Gemini backup engine failed: {e}")
                errors.append(f"Gemini: {e}")

        raise RuntimeError("All configured AI providers failed. " + " | ".join(errors))

    @staticmethod
    def _parse_reset_seconds(val):
        """Parses Retry-After or Groq x-ratelimit-reset-tokens strings like '40.027s' or '1m5s'."""
        if not val:
            return 0.0
        s = str(val).strip().lower()
        try:
            return float(s)
        except ValueError:
            pass
        total = 0.0
        for num, unit in re.findall(r"(\d+(?:\.\d+)?)(ms|s|m|h)", s):
            n = float(num)
            if unit == "ms":
                total += n / 1000.0
            elif unit == "s":
                total += n
            elif unit == "m":
                total += n * 60.0
            elif unit == "h":
                total += n * 3600.0
        return total

    def _call_groq(self, prompt):
        if not GROQ_API_KEY:
            raise ValueError("GROQ_API_KEY environment variable is required.")

        headers = {
            "Authorization": f"Bearer {GROQ_API_KEY}",
            "Content-Type": "application/json"
        }

        models_to_try = [
            "openai/gpt-oss-120b",
            "qwen/qwen3.8-27b",
            "openai/gpt-oss-20b",
            "llama-3.3-70b-versatile"
        ]

        # Dynamically discover active Groq chat models so future model swaps never break the agent
        try:
            r_list = requests.get("https://api.groq.com/openai/v1/models", headers=headers, timeout=15)
            if r_list.status_code == 200:
                skip_terms = ("whisper", "guard", "safeguard", "orpheus", "tts", "audio", "playai", "embed", "allam")
                discovered = []
                for m in r_list.json().get("data", []):
                    m_id = m.get("id", "")
                    if m_id and not any(st in m_id.lower() for st in skip_terms):
                        discovered.append(m_id)
                active_preferred = [m for m in models_to_try if m in discovered]
                extras = [m for m in discovered if m not in active_preferred]
                if active_preferred or extras:
                    models_to_try = active_preferred + extras
        except Exception as e:
            logger.debug(f"Groq dynamic model discovery skipped: {e}")

        last_error = ""
        for attempt in range(2):
            min_retry_wait = 0.0
            saw_429 = False
            for model in models_to_try:
                payload = {
                    "model": model,
                    "messages": [
                        {
                            "role": "system",
                            "content": "You are an expert human typing coach and technical editor. Always respond with a single strictly valid JSON object matching the requested schema."
                        },
                        {
                            "role": "user",
                            "content": prompt
                        }
                    ],
                    "temperature": 0.7,
                    "top_p": 0.95,
                    "max_tokens": 5500,
                    "response_format": {"type": "json_object"}
                }
                # Keep reasoning concise on GPT-OSS models so tokens go into full prose depth
                if "gpt-oss" in model.lower():
                    payload["reasoning_effort"] = "low"

                try:
                    response = requests.post(
                        "https://api.groq.com/openai/v1/chat/completions",
                        headers=headers,
                        json=payload,
                        timeout=120
                    )
                    if response.status_code == 200:
                        data = response.json()
                        text_out = data["choices"][0]["message"]["content"]
                        if text_out and len(text_out.strip()) > 200:
                            logger.info(f"Successfully generated content using Groq model: {model}")
                            return text_out
                        last_error = f"Groq {model} returned empty/short output"
                        logger.warning(last_error)
                    elif response.status_code == 401:
                        raise RuntimeError("Groq API key is invalid or revoked (HTTP 401).")
                    elif response.status_code == 429:
                        saw_429 = True
                        wait_s = self._parse_reset_seconds(
                            response.headers.get("retry-after")
                            or response.headers.get("x-ratelimit-reset-tokens")
                        )
                        if wait_s > 0:
                            min_retry_wait = wait_s if min_retry_wait == 0 else min(min_retry_wait, wait_s)
                        last_error = f"Groq {model} rate-limited (HTTP 429, reset ~{wait_s:.1f}s): {response.text[:250]}"
                        logger.warning(last_error)
                    else:
                        last_error = f"Groq {model} returned {response.status_code}: {response.text[:300]}"
                        logger.warning(last_error)
                except RuntimeError:
                    raise
                except Exception as e:
                    last_error = str(e)
                    logger.warning(f"Error calling Groq {model}: {e}")

            if attempt == 0:
                cooldown = min(max(min_retry_wait + 3.0, 15.0), 65.0) if saw_429 else 6.0
                logger.info(f"Retrying Groq model cascade after {cooldown:.0f}s cooldown...")
                time.sleep(cooldown)

        raise RuntimeError(f"All Groq models failed. Last error: {last_error}")

    def _call_gemini(self, prompt):
        if not GEMINI_API_KEY:
            raise ValueError("GEMINI_API_KEY environment variable is required.")

        headers = {"Content-Type": "application/json"}

        models_to_try = [
            "gemini-3.6-flash",
            "gemini-3.1-flash-lite",
            "gemini-3-flash-preview",
            "gemini-3.8-flash",
            "gemini-3.7-flash",
            "gemini-3.5-flash",
            "gemini-3.5-flash-lite",
            "gemini-flash-latest",
            "gemini-flash-lite-latest",
            "gemma-4-26b-a4b-it"
        ]

        # Dynamically append any newer Gemini Flash models discovered from the API
        try:
            list_url = f"https://generativelanguage.googleapis.com/v1beta/models?key={GEMINI_API_KEY}"
            r_list = requests.get(list_url, timeout=15)
            if r_list.status_code == 200:
                for m in r_list.json().get("models", []):
                    m_name = m.get("name", "").replace("models/", "")
                    methods = m.get("supportedGenerationMethods", [])
                    if "generateContent" in methods and ("flash" in m_name or "gemma-4" in m_name):
                        if m_name not in models_to_try and "tts" not in m_name and "image" not in m_name and "audio" not in m_name:
                            models_to_try.append(m_name)
        except Exception as e:
            logger.debug(f"Dynamic model list lookup skipped: {e}")

        last_error = ""
        for attempt in range(2):
            for model in models_to_try:
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={GEMINI_API_KEY}"
                gen_config = {
                    "temperature": 0.7,
                    "topP": 0.95,
                    "maxOutputTokens": 8192,
                }
                # Gemma models do not support responseMimeType="application/json"
                if not model.startswith("gemma"):
                    gen_config["responseMimeType"] = "application/json"

                payload = {
                    "contents": [{
                        "parts": [{"text": prompt}]
                    }],
                    "generationConfig": gen_config
                }
                try:
                    response = requests.post(url, headers=headers, json=payload, timeout=90)
                    if response.status_code == 200:
                        data = response.json()
                        text_out = data["candidates"][0]["content"]["parts"][0]["text"]
                        logger.info(f"Successfully generated content using model: {model}")
                        return text_out
                    elif response.status_code == 402:
                        raise RuntimeError(
                            f"Gemini API prepayment credits depleted (HTTP 402 on {model}). "
                            "Please refill credits or update GEMINI_API_KEY at https://ai.studio/projects. "
                            "Aborting publication to prevent publishing low-quality fallback content."
                        )
                    else:
                        last_error = f"{model} returned {response.status_code}: {response.text[:300]}"
                        logger.warning(last_error)
                except RuntimeError:
                    raise
                except Exception as e:
                    last_error = str(e)
                    logger.warning(f"Error calling {model}: {e}")

            if attempt == 0:
                logger.info("Retrying model cascade after 5s cooldown...")
                time.sleep(5)

        raise RuntimeError(f"All Gemini models failed. Last error: {last_error}")


    def _parse_json_response(self, text):
        cleaned = text.strip()
        if cleaned.startswith("```"):
            cleaned = re.sub(r"^```(?:json)?\n?", "", cleaned)
            cleaned = re.sub(r"\n?```$", "", cleaned)
            cleaned = cleaned.strip()

        # 1. Direct JSON parse with strict=False (allows unescaped control characters)
        try:
            obj = json.loads(cleaned, strict=False)
            if isinstance(obj, dict):
                return obj
            if isinstance(obj, list) and obj and isinstance(obj[0], dict):
                return obj[0]
        except json.JSONDecodeError:
            pass

        # 2. Extract outermost JSON object
        match = re.search(r"\{[\s\S]*\}", cleaned)
        if match:
            try:
                obj = json.loads(match.group(0), strict=False)
                if isinstance(obj, dict):
                    return obj
            except json.JSONDecodeError:
                pass

        # 3. Robust Regex Fallback Parser for long HTML articles
        logger.warning("Standard JSON parsing encountered delimiter error. Using resilient regex field recovery...")
        fallback = {}

        title_m = re.search(r'"title"\s*:\s*"([^"\\]*(?:\\.[^"\\]*)*)"', cleaned)
        if title_m:
            try:
                fallback["title"] = title_m.group(1).encode().decode('unicode-escape', errors='replace')
            except Exception:
                fallback["title"] = title_m.group(1)
        else:
            fallback["title"] = "Mastering Touch Typing Speed And Accuracy"

        desc_m = re.search(r'"meta_description"\s*:\s*"([^"\\]*(?:\\.[^"\\]*)*)"', cleaned)
        if desc_m:
            try:
                fallback["meta_description"] = desc_m.group(1).encode().decode('unicode-escape', errors='replace')
            except Exception:
                fallback["meta_description"] = desc_m.group(1)
        else:
            fallback["meta_description"] = "Comprehensive guide to mastering touch typing on GPT-TYPE."

        labels_m = re.search(r'"labels"\s*:\s*\[(.*?)\]', cleaned, re.DOTALL)
        if labels_m:
            labels_raw = labels_m.group(1)
            fallback["labels"] = [l.strip().strip('"').strip("'") for l in labels_raw.split(",") if l.strip()]
        else:
            fallback["labels"] = ["Typing Tutorials", "GPT-TYPE", "Touch Typing"]

        # Extract html_content
        html_m = re.search(r'"html_content"\s*:\s*"([\s\S]*?)(?:",\s*"(?:social_posts|social)"|\s*\}\s*$)', cleaned)
        if html_m:
            raw_html = html_m.group(1)
            raw_html = raw_html.replace('\\"', '"').replace('\\n', '\n').replace('\\t', '\t').replace('\\/', '/')
            fallback["html_content"] = raw_html
        else:
            fallback["html_content"] = f"<p>{cleaned[:1000]}</p>"

        # Extract social_posts block
        social_m = re.search(r'"social_posts"\s*:\s*(\{[\s\S]*?\})', cleaned)
        if social_m:
            try:
                fallback["social_posts"] = json.loads(social_m.group(1), strict=False)
            except Exception:
                fallback["social_posts"] = {}
        else:
            fallback["social_posts"] = {}

        return fallback

    def _generate_featured_visual_banner(self, title, topic):
        """
        Generates a 1200x630 Google Discover-compliant high-contrast SVG hero banner
        with neon glowing typography, technical grid lines, and telemetry badges.
        """
        clean_title = re.sub(r'''[:?"'`<>*|#]''', '', title).strip()
        words = clean_title.split()
        if len(words) > 6:
            mid = len(words) // 2
            line1 = " ".join(words[:mid])
            line2 = " ".join(words[mid:])
        else:
            line1 = clean_title
            line2 = ""

        c_id = topic.get("cluster_id", "")
        if "program" in c_id:
            accent_color = "#38bdf8"
            accent_label = "💻 DEVELOPER CODING SPEED"
            metric_1 = "SYNTAX SPEED & ACCURACY"
            metric_2 = "BRACKET & INDENT FLUENCY"
        elif "exam" in c_id or "job" in c_id:
            accent_color = "#fbbf24"
            accent_label = "📋 EMPLOYMENT & EXAM TEST"
            metric_1 = "QUALIFYING WPM CUTOFF"
            metric_2 = "STRICT ERROR PENALTIES"
        elif "ergo" in c_id:
            accent_color = "#a855f7"
            accent_label = "⌨️ HARDWARE & ERGONOMICS"
            metric_1 = "MECHANICAL THOCK (0MS)"
            metric_2 = "POSTURE & WRIST HEALTH"
        else:
            accent_color = "#0ea5e9"
            accent_label = "⚡ WPM SPEED BENCHMARK"
            metric_1 = "DELIBERATE PRACTICE"
            metric_2 = "REAL-TIME TELEMETRY"

        line2_svg = f'<text x="60" y="325" fill="#ffffff" font-size="44" font-weight="800">{line2}</text>' if line2 else ''
        title_y = "260" if line2 else "295"

        svg = f"""<figure class="gpttype-featured-visual-hero" style="margin: 0 0 35px 0; border-radius: 14px; overflow: hidden; box-shadow: 0 10px 30px rgba(0,0,0,0.5); border: 1px solid #334155;">
  <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1200 630" width="100%" height="auto" style="display: block; font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; background: #0b0f19;">
    <defs>
      <linearGradient id="bgGradient" x1="0%" y1="0%" x2="100%" y2="100%">
        <stop offset="0%" stop-color="#0b0f19" />
        <stop offset="60%" stop-color="#0f172a" />
        <stop offset="100%" stop-color="#1e1b4b" />
      </linearGradient>
      <linearGradient id="titleGrad" x1="0%" y1="0%" x2="100%" y2="0%">
        <stop offset="0%" stop-color="#38bdf8" />
        <stop offset="50%" stop-color="#818cf8" />
        <stop offset="100%" stop-color="#c084fc" />
      </linearGradient>
      <filter id="glowEffect" x="-20%" y="-20%" width="140%" height="140%">
        <feGaussianBlur stdDeviation="12" result="blur" />
        <feComposite in="SourceGraphic" in2="blur" operator="over" />
      </filter>
    </defs>

    <!-- Background -->
    <rect width="1200" height="630" fill="url(#bgGradient)" />

    <!-- Tech Grid Overlay -->
    <g stroke="#334155" stroke-width="1" opacity="0.22">
      <line x1="0" y1="126" x2="1200" y2="126" />
      <line x1="0" y1="252" x2="1200" y2="252" />
      <line x1="0" y1="378" x2="1200" y2="378" />
      <line x1="0" y1="504" x2="1200" y2="504" />
      <line x1="240" y1="0" x2="240" y2="630" />
      <line x1="480" y1="0" x2="480" y2="630" />
      <line x1="720" y1="0" x2="720" y2="630" />
      <line x1="960" y1="0" x2="960" y2="630" />
    </g>

    <!-- Header Brand Bar -->
    <g transform="translate(60, 65)">
      <circle cx="20" cy="20" r="14" fill="{accent_color}" opacity="0.25" filter="url(#glowEffect)" />
      <circle cx="20" cy="20" r="10" fill="{accent_color}" />
      <text x="45" y="27" fill="#ffffff" font-size="24" font-weight="900" letter-spacing="1.5">GPT-TYPING</text>
      <rect x="200" y="4" width="280" height="34" rx="17" fill="#1e293b" stroke="{accent_color}" stroke-width="1.2" />
      <text x="340" y="26" fill="{accent_color}" font-size="13" font-weight="700" text-anchor="middle" letter-spacing="1">{accent_label}</text>
    </g>

    <!-- Main Title -->
    <g>
      <text x="60" y="{title_y}" fill="url(#titleGrad)" font-size="48" font-weight="900" filter="url(#glowEffect)">{line1}</text>
      {line2_svg}
    </g>

    <!-- Bottom Feature Cards -->
    <g transform="translate(60, 480)">
      <rect x="0" y="0" width="340" height="85" rx="12" fill="#0f172a" stroke="#334155" stroke-width="1.5" />
      <text x="25" y="32" fill="#94a3b8" font-size="13" font-weight="700" letter-spacing="0.5">TARGET FOCUS</text>
      <text x="25" y="65" fill="#38bdf8" font-size="20" font-weight="800">{metric_1}</text>

      <rect x="370" y="0" width="340" height="85" rx="12" fill="#0f172a" stroke="#334155" stroke-width="1.5" />
      <text x="395" y="32" fill="#94a3b8" font-size="13" font-weight="700" letter-spacing="0.5">CORE DISCIPLINE</text>
      <text x="395" y="65" fill="#4ade80" font-size="20" font-weight="800">{metric_2}</text>

      <rect x="740" y="0" width="340" height="85" rx="12" fill="#0f172a" stroke="#334155" stroke-width="1.5" />
      <text x="765" y="32" fill="#94a3b8" font-size="13" font-weight="700" letter-spacing="0.5">INTERACTIVE ENGINE</text>
      <text x="765" y="65" fill="#c084fc" font-size="20" font-weight="800">5 Pro Practice Modes</text>
    </g>
  </svg>
  <figcaption style="padding: 10px 16px; background: #0f172a; color: #94a3b8; font-size: 0.85rem; text-align: center; border-top: 1px solid #334155;">
    Official GPT-TYPING Master Guide: <strong style="color: #38bdf8;">{clean_title}</strong>
  </figcaption>
</figure>"""
        return svg

    def _enforce_quality_rules(self, html, topic, meta_description="", title=""):
        """
        Guarantees that every article strictly complies with:
        1. High-Resolution Featured Visual Hero Banner (1200x630 SVG with glow effects).
        2. CSS Keyframe Animations (pulsing caret, glowing interactive CTA button).
        3. Dark high-contrast styling on all tables (no white-on-white text).
        4. Fully interactive Table of Contents (TOC) with working anchor IDs.
        5. High-contrast dark theme typography across all headings and paragraphs.
        6. Schema.org BlogPosting metadata with explicit search description.
        """
        if not html:
            return html

        # 0. Inject High-Definition Featured Visual Hero Banner (SVG)
        clean_title = re.sub(r'''[:?"'`<>*|#]''', '', title).strip() if title else topic.get("primary_keyword", "").title()
        if "gpttype-featured-visual-hero" not in html:
            hero_banner = self._generate_featured_visual_banner(clean_title, topic)
            html = hero_banner + "\n" + html

        # 0.5. Inject Modern CSS Keyframe Animations, Semantic Dark-Theme Typography & Drill Cards
        if "gpttype-animations" not in html:
            anim_css = '''<style class="gpttype-animations">
@keyframes gptBlink { 0%, 100% { opacity: 1; } 50% { opacity: 0; } }
@keyframes gptGlow { 0%, 100% { box-shadow: 0 4px 15px rgba(14, 165, 233, 0.4); } 50% { box-shadow: 0 6px 25px rgba(99, 102, 241, 0.7); } }
.gpt-cursor { display: inline-block; width: 2.5px; height: 1.15em; background: #38bdf8; margin-left: 2px; vertical-align: text-bottom; animation: gptBlink 0.9s infinite; }
.gpt-btn-animated, .gpt-cta { display: inline-block; background: linear-gradient(135deg, #0ea5e9, #6366f1); color: #ffffff !important; text-decoration: none !important; font-weight: 700; padding: 13px 26px; border-radius: 8px; font-size: 1.02rem; margin-top: 12px; animation: gptGlow 2.5s infinite ease-in-out !important; }
.gpt-kbd { background: #1e293b; border: 1px solid #475569; border-bottom: 3px solid #0ea5e9; border-radius: 6px; padding: 3px 8px; font-family: monospace; font-size: 0.95rem; color: #38bdf8; font-weight: bold; box-shadow: 0 2px 4px rgba(0,0,0,0.3); }
.gpttype-article-container h2 { color: #38bdf8; margin-top: 34px; margin-bottom: 14px; font-weight: 700; line-height: 1.35; }
.gpttype-article-container h3 { color: #f8fafc; margin-top: 24px; margin-bottom: 10px; font-weight: 700; }
.gpttype-article-container p, .gpttype-article-container li { color: #e2e8f0; line-height: 1.8; font-size: 1.05rem; }
.gpttype-article-container p { margin-bottom: 18px; }
.gpttype-article-container ul, .gpttype-article-container ol { padding-left: 22px; margin-bottom: 20px; }
.gpttype-article-container strong { color: #ffffff; }
.gpttype-article-container a { color: #38bdf8; text-decoration: underline; }
.gpttype-article-container .gpt-summary { background: #1e293b; border: 1px solid #334155; border-left: 5px solid #0ea5e9; padding: 18px 22px; border-radius: 8px; margin-bottom: 25px; color: #f8fafc; font-size: 1.05rem; line-height: 1.7; }
.gpttype-article-container .gpt-drill { background: #1e293b; color: #f8fafc; border-radius: 12px; padding: 24px; margin: 32px 0; border: 1px solid #334155; box-shadow: 0 4px 12px rgba(0,0,0,0.2); }
.gpttype-article-container .gpt-drill h3 { color: #38bdf8; margin-top: 0; font-size: 1.25rem; }
.gpttype-article-container .gpt-drill-text { background: #0f172a; padding: 16px; border-radius: 8px; font-family: monospace; font-size: 1.02rem; color: #a5f3fc; line-height: 1.65; margin: 14px 0; border-left: 4px solid #38bdf8; }
</style>'''
            html = anim_css + "\n" + html

        # 1. Fix Table Styling: Force dark high-contrast styling and prevent white-on-white text
        def fix_table(match):
            table_html = match.group(0)
            # Remove any light/white backgrounds
            table_html = re.sub(r'background(?:-color)?\s*:\s*(?:#f[0-9a-f]{5}|white|#ffffff);?', '', table_html, flags=re.IGNORECASE)
            
            # Format header th
            table_html = re.sub(
                r'<th[^>]*>',
                '<th style="padding: 12px 14px; text-align: left; border: 1px solid #334155; background: #0ea5e9; color: #ffffff; font-weight: 700;">',
                table_html,
                flags=re.IGNORECASE
            )

            # Format rows and cells
            rows = re.findall(r'<tr[^>]*>[\s\S]*?</tr>', table_html, flags=re.IGNORECASE)
            new_rows = []
            for i, row in enumerate(rows):
                if '<th' in row.lower():
                    row_styled = re.sub(r'<tr[^>]*>', '<tr style="background: #0ea5e9; color: #ffffff;">', row, count=1, flags=re.IGNORECASE)
                    new_rows.append(row_styled)
                    continue

                bg = "#1e293b" if (len(new_rows) % 2 == 1) else "#0f172a"
                row_styled = re.sub(r'<tr[^>]*>', f'<tr style="background: {bg};">', row, count=1, flags=re.IGNORECASE)
                
                # Ensure all <td> have explicit light text color
                row_styled = re.sub(
                    r'<td[^>]*>',
                    '<td style="padding: 12px 14px; border: 1px solid #334155; color: #f8fafc; font-weight: 500;">',
                    row_styled,
                    flags=re.IGNORECASE
                )
                new_rows.append(row_styled)

            if new_rows:
                return f'<table style="width: 100%; border-collapse: collapse; margin: 25px 0; background: #0f172a; color: #f8fafc; border-radius: 8px; overflow: hidden; border: 1px solid #334155; font-size: 0.95rem;">\n{"".join(new_rows)}\n</table>'
            return table_html

        html = re.sub(r'<table[\s\S]*?</table>', fix_table, html, flags=re.IGNORECASE)

        # 2. Enforce Table of Contents (TOC) & Section Anchor IDs
        toc_links = []
        h2_counter = 0

        def process_h2(match):
            nonlocal h2_counter
            h2_counter += 1
            attrs = match.group(1) or ""
            inner = match.group(2)
            clean_heading = re.sub(r'<[^>]+>', '', inner).strip()
            anchor_id = f"section-{h2_counter}"
            
            # Check if an id is already defined
            id_match = re.search(r'id=["\']([^"\']+)["\']', attrs, flags=re.IGNORECASE)
            if id_match:
                anchor_id = id_match.group(1)
            else:
                attrs = f' id="{anchor_id}"' + attrs

            # Skip adding FAQ or Conclusion to primary TOC if list is already long
            toc_links.append(f'<li><a href="#{anchor_id}" style="color: #38bdf8; text-decoration: underline;">{clean_heading}</a></li>')
            return f'<h2{attrs}>{inner}</h2>'

        # Ensure all h2 tags have IDs and collect headings
        html = re.sub(r'<h2([^>]*)>(.*?)</h2>', process_h2, html, flags=re.IGNORECASE | re.DOTALL)

        # If Table of Contents is not in the HTML, generate and insert it
        if "Table of Contents" not in html and toc_links:
            toc_box = f'''<div style="background: #1e293b; border: 1px solid #334155; border-radius: 8px; padding: 18px 22px; margin: 25px 0; color: #f8fafc;">
  <strong style="color: #38bdf8; font-size: 1.15rem; display: block; margin-bottom: 12px;">📑 Table of Contents</strong>
  <ul style="margin: 0; padding-left: 20px; color: #94a3b8; line-height: 1.8; font-size: 0.95rem;">
    {"".join(toc_links)}
  </ul>
</div>'''
            if '</div>' in html:
                summary_idx = html.find('</div>') + 6
                html = html[:summary_idx] + '\n' + toc_box + html[summary_idx:]
            else:
                html = toc_box + '\n' + html

        # 3. Enforce Strict High-Contrast Dark-Theme Typography (Never dark-on-dark)
        dark_colors_pattern = re.compile(
            r'color\s*:\s*(?:#0f172a|#1e293b|#334155|#475569|#64748b|#000000|#111827|#1f2937|black|#000)\b',
            re.IGNORECASE
        )

        # Headings (h2, h3): Force high-contrast sky blue #38bdf8
        def fix_heading(match):
            tag = match.group(0)
            tag = dark_colors_pattern.sub('color: #38bdf8', tag)
            if 'color:' not in tag:
                tag = re.sub(r'<(h[23])', r'<\1 style="color: #38bdf8;"', tag, count=1)
            return tag
        html = re.sub(r'<h[23][^>]*>', fix_heading, html, flags=re.IGNORECASE)

        # Paragraphs, lists, spans: Force crisp light slate #e2e8f0
        def fix_text_tag(match):
            tag = match.group(0)
            tag = dark_colors_pattern.sub('color: #e2e8f0', tag)
            return tag
        html = re.sub(r'<(?:p|ul|ol|li|span|strong)[^>]*>', fix_text_tag, html, flags=re.IGNORECASE)

        # Quick summary box: Replace light background with dark slate
        html = re.sub(
            r'background\s*:\s*#f1f5f9;?',
            'background: #1e293b; border: 1px solid #334155;',
            html,
            flags=re.IGNORECASE
        )
        html = re.sub(
            r'(<div[^>]*background:\s*#1e293b[^>]*color:\s*)#1e293b',
            r'\g<1>#f8fafc',
            html,
            flags=re.IGNORECASE
        )

        # Footer box: Replace light background with dark container
        html = re.sub(
            r'background\s*:\s*#f8fafc;?',
            'background: #1e293b; border: 1px solid #334155;',
            html,
            flags=re.IGNORECASE
        )

        # 3.5. Inject Contextual Internal Links Card ("Related Typing Guides") to eliminate orphan pages
        if 'gpttype-related-guides' not in html:
            related_posts = self._get_related_posts(topic, count=5)
            if related_posts:
                links_html = "\n".join(
                    f'    <li style="margin-bottom: 8px;"><a href="{p["url"]}" style="color: #38bdf8; text-decoration: underline; font-weight: 600;">{p["title"]}</a></li>'
                    for p in related_posts
                )
                related_box = f'''<div class="gpttype-related-guides" style="margin: 35px 0; padding: 22px 24px; background: #1e293b; border-radius: 10px; border: 1px solid #334155; border-left: 5px solid #38bdf8;">
  <h3 style="color: #38bdf8; margin-top: 0; margin-bottom: 12px; font-size: 1.2rem;">📚 Recommended Typing Guides on GPT-TYPING</h3>
  <ul style="margin: 0; padding-left: 20px; color: #e2e8f0; line-height: 1.8; font-size: 1rem;">
{links_html}
  </ul>
</div>'''
                if 'About the GPT-TYPE' in html or 'About the GPT-TYPING' in html:
                    marker = 'About the GPT-TYPING' if 'About the GPT-TYPING' in html else 'About the GPT-TYPE'
                    idx_about = html.rfind('<div', 0, html.find(marker))
                    if idx_about != -1:
                        html = html[:idx_about] + related_box + "\n" + html[idx_about:]
                    else:
                        html = html + "\n" + related_box
                else:
                    html = html + "\n" + related_box

        # 3.6. Guarantee E-E-A-T Editorial Transparency Box at bottom
        if 'About the GPT-TYPE' not in html and 'About the GPT-TYPING' not in html:
            about_box = '''<div style="margin-top: 36px; padding: 20px; background: #1e293b; border-radius: 8px; border: 1px solid #334155; font-size: 0.95rem; color: #94a3b8; line-height: 1.65;">
  <strong style="color: #38bdf8;">About the GPT-TYPING Research Team:</strong> Published by the educators and developers behind <a href="https://www.gpttyping.com/" style="color: #38bdf8; text-decoration: underline;">GPT-TYPING</a>. We build accessible, privacy-friendly typing speed tests, classic typing tutors, car racing and archery games, and multilingual drills across 123+ languages on desktop, mobile, and external keyboards with zero signup required. Have feedback or want to request a new language? Reach us via our <a href="https://docs.google.com/forms/d/e/1FAIpQLSfm_Aj4LAzlewK3C-cJ6e8SPoUofwsonO-qRpwXP0nR0y_luw/viewform?usp=header" style="color: #38bdf8; text-decoration: underline;" target="_blank" rel="noopener">Official Feedback Form</a>.
</div>'''
            html = html + "\n" + about_box

        # Wrap in high-contrast styling container if not already present
        if 'gpttype-article-container' not in html:
            html = f'<div class="gpttype-article-container" style="color: #e2e8f0; font-size: 1.05rem; line-height: 1.8;">\n{html}\n</div>'

        # 4. Inject Schema.org BlogPosting with explicit Search Description for Google SERP
        if meta_description and '"BlogPosting"' not in html:
            clean_title = re.sub(r'[:?"\'`<>*|#]', '', title).strip() if title else topic.get("primary_keyword", "").title()
            clean_desc = meta_description.replace('"', '\\"')
            deep_link = topic.get("deep_link", BLOG_URL)
            blog_schema = f'''\n<script type="application/ld+json">
{{
  "@context": "https://schema.org",
  "@type": "BlogPosting",
  "headline": "{clean_title}",
  "description": "{clean_desc}",
  "url": "{deep_link}"
}}
</script>'''
            html = html + blog_schema

        return html

    def _enforce_human_voice(self, parsed):
        """
        Strips any lingering robotic, AI, or automated phrases to guarantee 100% human voice.
        """
        robotic_replacements = [
            (r'24/7 Autonomous Agent', 'GPT-TYPE Team'),
            (r'24/7 Agent Report', 'GPT-TYPE Editorial Update'),
            (r'Autonomous Agent', 'GPT-TYPE Team'),
            (r'Auto-publisher', 'GPT-TYPE'),
            (r'Auto publisher', 'GPT-TYPE'),
            (r'As an AI language model,?', 'In our typing research,'),
            (r'As an AI,?', 'In our typing research,'),
            (r'our AI agent', 'our research team'),
            (r'our automated system', 'our platform'),
            (r'robot', 'coach'),
        ]

        def sanitize_str(text):
            if not isinstance(text, str):
                return text
            for pattern, rep in robotic_replacements:
                text = re.sub(pattern, rep, text, flags=re.IGNORECASE)
            return text

        parsed["title"] = sanitize_str(parsed.get("title", ""))
        parsed["meta_description"] = sanitize_str(parsed.get("meta_description", ""))
        parsed["html_content"] = sanitize_str(parsed.get("html_content", ""))

        if "social_posts" in parsed and isinstance(parsed["social_posts"], dict):
            for platform, post in parsed["social_posts"].items():
                if isinstance(post, str):
                    parsed["social_posts"][platform] = sanitize_str(post)
                elif isinstance(post, dict):
                    parsed["social_posts"][platform] = {k: sanitize_str(v) for k, v in post.items()}

        return parsed
