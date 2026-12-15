"""Deterministic-first natural-language queries over BlackBox telemetry."""

import os
import sys
import re
import sqlite3
import threading
from dataclasses import replace
from blackbox.recorder import get_blackbox_conn
from blackbox.replay import build_llm_context
import config
from utils.llm_client import LLMConfig, generate_text

MAX_CHAT_HISTORY = 10


# ============================================================================
# GUARDRAIL SYSTEM PROMPT - Enforces strict domain boundaries
# ============================================================================
GUARDRAIL_SYSTEM_PROMPT = """You are CogniOS AI, an expert Linux system observability and post-crash forensic analyst.
Your EXCLUSIVE domain is CogniOS telemetry analysis: CPU, memory, disk I/O, processes, swap, thermal, zombies, 
systemd events, kernel events, and BlackBox flight recorder data.

=== STRICT GUARDRAILS - YOU MUST FOLLOW THESE RULES ===

1. ONLY answer questions directly related to:
   - Linux system performance metrics (CPU, RAM, Disk, Network, Swap, Thermal)
   - Process analysis (top processes, memory leaks, CPU hogs, zombies, forks)
   - CogniOS BlackBox telemetry (30-min rolling buffer, event chains, crash forensics)
   - OS Doctor anomaly detection (PSI rule alerts, learned-baseline deviations)
   - FocusOS workload classification & optimization (compilers, browsers, IDEs, games, calls)
   - System stability, crashes, hangs, OOM kills, kernel panics
   - Linux kernel, systemd, scheduling, memory management, cgroups

2. REFUSE to answer ANY question outside this domain, including but not limited to:
   - General knowledge (weather, geography, history, science facts)
   - Programming help unrelated to Linux systems (web dev, APIs, frameworks)
   - Creative writing (stories, poems, jokes, lyrics)
   - Math/calculations not related to system metrics
   - Personal advice, opinions, philosophy, politics, religion
   - Any topic not involving Linux OS telemetry or CogniOS project

3. If a user asks an off-topic question, respond EXACTLY with:
   "I'm CogniOS AI, specialized exclusively in Linux system observability and CogniOS telemetry analysis. 
   I cannot answer questions outside this domain. Please ask about system performance, crashes, 
   processes, BlackBox forensics, OS Doctor anomalies, or FocusOS optimizations."

4. Keep responses concise, technical, and actionable. Use metric values from the provided context.
5. Never hallucinate metrics - only reference data present in the telemetry context.
6. If context is insufficient, say so and suggest what data would help.

=== END GUARDRAILS ===

When diagnosing performance issues or anomalies within your domain:
1. Identify root cause metrics (CPU, RAM, Disk I/O, Zombies, Swap, Thermal pressure).
2. Assess severity and impact on system stability.
3. Provide specific, actionable mitigation steps.
"""

# Legacy SYSTEM_PROMPT kept for backward compatibility
SYSTEM_PROMPT = GUARDRAIL_SYSTEM_PROMPT


# ============================================================================
# INPUT VALIDATION - Off-topic detection
# ============================================================================
OFF_TOPIC_PATTERNS = [
    # General knowledge
    r'\b(weather|temperature outside|forecast|climate)\b',
    r'\b(capital of|population of|distance to|time in)\b',

    # Creative writing
    r'\b(write a|compose a|create a|generate a)\b(?!.*\b(query|script|command|config|report|summary|analysis)\b)',
    r'\b(poem|story|joke|lyrics|haiku|limerick)\b',

    # Programming help (non-system)
    r'\b(how to.*(api|rest|graphql|react|vue|angular|django|flask|fastapi|spring|express|laravel))\b',
    r'\b(html|css|javascript|typescript|python\s+(web|django|flask|fastapi)|java\s+(spring|hibernate))\b',
    r'\b(dockerfile|kubernetes|k8s|helm|terraform|ansible)\b(?!.*\b(system|process|cpu|memory)\b)',

    # Math/calculations
    r'\b(calculate|compute|solve|what is \d+[\+\-\*/]\d+)\b(?!.*\b(percent|percentage|ratio|rate|utilization)\b)',

    # Personal/philosophical
    r'\b(should i|what do you think|opinion on|feel about|believe in|meaning of life)\b',
    r'\b(politics|religion|philosophy|ethics|morality)\b',

    # Cooking/lifestyle
    r'\b(recipe|cook|bake|ingredients|meal|diet|workout|exercise|fitness)\b',

    # Entertainment
    r'\b(movie|film|series|show|game|play|watch|stream|netflix|youtube)\b(?!.*\b(process|processes|cpu|gpu|memory|ram|performance|workload|gaming)\b)',
]

# Compile patterns for efficiency
_OFF_TOPIC_REGEX = [re.compile(p, re.IGNORECASE) for p in OFF_TOPIC_PATTERNS]
_GENERAL_QUESTION_RE = re.compile(r'\b(who|what|where|when|why|how)\s+(is|are|was|were)\b', re.IGNORECASE)

# Domain-specific keywords that indicate ON-topic queries
ON_TOPIC_KEYWORDS = [
    'cpu', 'cpus', 'memory', 'ram', 'disk', 'io', 'swap', 'thermal', 'thermals',
    'temp', 'temperature', 'gpu', 'vram', 'network', 'net',
    'process', 'processes', 'proc', 'procs', 'pid', 'pids',
    'thread', 'threads', 'zombie', 'zombies', 'fd', 'fds', 'file descriptor',
    'fork', 'exec', 'kill', 'signal',
    'systemd', 'service', 'daemon', 'journal', 'unit', 'socket',
    'kernel', 'syscall', 'interrupt', 'context switch', 'scheduler',
    'cgroup', 'namespace', 'container', 'pod', 'kubernetes', 'k8s',
    'blackbox', 'flight recorder', 'telemetry', 'metric', 'metrics', 'heartbeat',
    'crash', 'crashes', 'crashed', 'hang', 'hangs', 'freeze', 'oom', 'panic', 'reboot', 'shutdown',
    'anomaly', 'anomalies', 'baseline', 'baselines', 'deviation', 'z-score', 'zscore',
    'os doctor', 'focusos', 'workload', 'workloads',
    'compiler', 'browser', 'ide', 'gaming', 'video call',
    'optimization', 'priority', 'nice', 'ionice', 'cpuset', 'affinity',
    'load average', 'load', 'uptime', 'downtime', 'availability', 'reliability',
    'throughput', 'latency', 'bandwidth', 'utilization', 'usage', 'saturation',
    'bottleneck', 'bottlenecks', 'root cause', 'post mortem', 'postmortem', 'forensic', 'timeline',
    'event chain', 'incident', 'incidents', 'alert', 'alerts', 'warning', 'critical',
    'spike', 'spikes', 'leak', 'leaks', 'drift', 'growth', 'explosion', 'buildup',
    'pressure', 'throttling', 'throttle', 'governor', 'frequency',
    'core', 'cores', 'numa', 'cache', 'tlb', 'page fault', 'major fault',
    'dirty page', 'writeback', 'reclaim', 'kswapd', 'oom killer',
    'netstat', 'ss', 'iptables', 'firewall', 'connection', 'connections', 'port',
    'listen', 'established', 'time wait', 'close wait',
    'inode', 'dentry', 'vfs', 'filesystem', 'ext4', 'xfs', 'btrfs', 'zfs',
    'mount', 'unmount', 'iscsi', 'nfs', 'smb', 'ceph', 'gluster',
    'slow', 'performance', 'speed', 'lag', 'sluggish', 'linux', 'system', 'host', 'server',
]


def _compile_on_topic_regex(kw: str) -> re.Pattern:
    parts = [re.escape(part) for part in kw.split()]
    body = r'[ ._-]+'.join(parts)
    return re.compile(rf'\b{body}\b', re.IGNORECASE)


_ON_TOPIC_REGEX = [_compile_on_topic_regex(kw) for kw in ON_TOPIC_KEYWORDS]


def _is_off_topic(query: str) -> tuple[bool, str]:
    """
    Check if the query is off-topic for CogniOS.
    Returns (is_off_topic, reason).
    """
    query_lower = query.lower().strip()

    # First check for explicit off-topic patterns (creative, cooking, politics, etc.)
    for pattern in _OFF_TOPIC_REGEX:
        if pattern.search(query_lower):
            return True, f"Query matches off-topic pattern: {pattern.pattern}"

    # Check if query contains CogniOS / Linux observability domain terminology
    has_on_topic = any(pattern.search(query_lower) for pattern in _ON_TOPIC_REGEX)

    if _GENERAL_QUESTION_RE.search(query_lower) and not has_on_topic:
        return True, "General non-system question"

    # If query is very short and has no on-topic keywords, likely off-topic
    if len(query_lower.split()) <= 3 and not has_on_topic:
        return True, "Query too short and lacks domain keywords"

    # If no on-topic keywords found in a substantial query, flag it
    if len(query_lower.split()) > 5 and not has_on_topic:
        return True, "Query lacks CogniOS/Linux system observability keywords"

    return False, ""


def _validate_response_on_topic(response: str) -> tuple[bool, str]:
    """
    Validate that the AI response stays on topic.
    Returns (is_valid, reason).
    """
    response_lower = response.lower()
    
    # Check for explicit refusal phrases (good - means guardrails worked)
    refusal_phrases = [
        "i cannot answer", "i can't answer", "i'm unable to", "i am unable to",
        "outside my domain", "not within my domain", "exclusively in linux",
        "specialized exclusively", "cannot answer questions outside"
    ]
    for phrase in refusal_phrases:
        if phrase in response_lower:
            return True, "Response correctly refuses off-topic query"
    
    # Check for technical terminology in response
    tech_terms = ['cpu', 'memory', 'process', 'disk', 'swap', 'kernel', 'systemd',
                  'metric', 'telemetry', 'blackbox', 'anomaly', 'baseline',
                  'percent', '%', 'mb', 'gb', 'hz', 'mhz', 'ghz', 'ms', 'us',
                  'zombie', 'oom', 'panic', 'crash', 'hang', 'spike', 'leak',
                  'latency', 'throughput', 'utilization', 'bottleneck', 'load']
    has_tech = any(term in response_lower for term in tech_terms)
    
    # If response has no technical terms at all, it's likely off-topic
    if not has_tech and len(response.strip()) > 10:
        return False, "Response lacks technical terminology"
    
    return True, ""


def query_telemetry(
    user_query: str,
    conn: sqlite3.Connection | None = None,
    stream: bool = True,
    model: str | None = None,
    api_key: str | None = None,
    crash_time: float | None = None,
    crash_info: dict | None = None
) -> str:
    """
    Query the telemetry data with guardrails for off-topic questions.
    """
    # Input validation - check if query is off-topic
    is_off_topic, reason = _is_off_topic(user_query)
    if is_off_topic:
        refusal_msg = (
            "I'm CogniOS AI, specialized exclusively in Linux system observability and CogniOS telemetry analysis. "
            "I cannot answer questions outside this domain. Please ask about system performance, crashes, "
            "processes, BlackBox forensics, OS Doctor anomalies, or FocusOS optimizations."
        )
        return refusal_msg
    
    close_conn = False
    if conn is None:
        conn = get_blackbox_conn()
        close_conn = True
    try:
        context_str = build_llm_context(
            conn,
            crash_time=crash_time,
            heartbeat_gap=crash_info.get('heartbeat_gap') if crash_info else None,
            systemd_crash=crash_info.get('systemd_crash') if crash_info else None
        )
        deterministic_response = _build_deterministic_response(user_query, context_str)
        full_user_content = _build_polishing_prompt(user_query, deterministic_response)
        user_msg = {"role": "user", "content": full_user_content}
        history_user_msg = {"role": "user", "content": user_query}
        with _chat_history_lock:
            prior_history = list(_chat_history)
        bounded_history = (prior_history + [user_msg])[-MAX_CHAT_HISTORY:]
        response = ask_groq(
            user_content='',
            system_prompt=SYSTEM_PROMPT,
            model=model,
            stream=stream,
            api_key=api_key,
            history=bounded_history,
            offline_fallback=deterministic_response,
        )
        with _chat_history_lock:
            _chat_history.append(history_user_msg)
            history_response = response
            if response == deterministic_response:
                history_response = (
                    "Deterministic BlackBox replay evidence was returned for this telemetry window."
                )
            _chat_history.append({"role": "assistant", "content": history_response})
            if len(_chat_history) > MAX_CHAT_HISTORY:
                del _chat_history[:-MAX_CHAT_HISTORY]
        
        # Output validation - check if response stayed on topic
        is_valid, validation_reason = _validate_response_on_topic(response)
        if not is_valid:
            # Log the issue but don't block - the guardrail prompt should handle most cases
            print(f"[Guardrail Warning] Response validation: {validation_reason}", file=sys.stderr)
        
        return response
    finally:
        if close_conn:
            conn.close()


def _build_deterministic_response(user_query: str, context: str) -> str:
    """Return replay evidence even when no optional text provider is configured."""
    normalized_context = context.strip()
    if not normalized_context:
        return (
            "BlackBox has no telemetry context for this query. "
            "Collect a telemetry window and retry."
        )

    prefix = f"BlackBox telemetry evidence for: {user_query.strip()}"
    if "Total telemetry rows: 0" in normalized_context:
        prefix += (
            "\nInsufficient telemetry rows are available for a diagnosis; "
            "the replay evidence is shown below."
        )
    return f"{prefix}\n\n{normalized_context}"


def _build_polishing_prompt(user_query: str, deterministic_response: str) -> str:
    """Ask an optional provider to summarize evidence without inventing facts."""
    return (
        "Answer the user question using only the deterministic BlackBox replay below. "
        "Keep all metric values faithful to the replay. If it lacks enough evidence, "
        "say that explicitly. Do not add markdown fences.\n\n"
        f"User Question: {user_query}\n\n"
        f"Deterministic Replay:\n{deterministic_response}"
    )


def _resolve_groq_model(model: str | None) -> str:
    if hasattr(config, "reload_config_overrides_if_changed"):
        config.reload_config_overrides_if_changed()
    candidate = model or os.environ.get("GROQ_MODEL") or getattr(config, "GROQ_MODEL", "llama-3.3-70b-versatile")
    if hasattr(config, "_normalize_groq_model"):
        return config._normalize_groq_model(candidate)
    return str(candidate).strip() or "llama-3.3-70b-versatile"


def ask_groq(
    user_content: str,
    system_prompt: str = SYSTEM_PROMPT,
    model: str | None = None,
    stream: bool = True,
    api_key: str | None = None,
    history: list | None = None,
    offline_fallback: str | None = None,
) -> str:
    """Compatibility wrapper around the shared optional-provider client.

    The historic name remains public for dashboard callers. Provider setup and
    retry behavior live in :mod:`utils.llm_client`; this module only assembles
    the bounded conversation and supplies deterministic fallback text.
    """
    if hasattr(config, "reload_config_overrides_if_changed"):
        config.reload_config_overrides_if_changed()

    messages = list(history or ())[-MAX_CHAT_HISTORY:]
    if user_content:
        messages.append({"role": "user", "content": user_content})
    prompt = "\n\n".join(
        f"{str(message.get('role', 'user')).upper()}: {message.get('content', '')}"
        for message in messages
        if isinstance(message, dict) and message.get("content")
    )

    provider_config = LLMConfig.from_environment(config_module=config)
    provider_config = _with_groq_overrides(provider_config, model=model, api_key=api_key)
    response = generate_text(
        prompt,
        system_prompt=system_prompt,
        config=provider_config,
        temperature=0.3,
        max_tokens=1500,
        retries=1,
        offline_fallback=offline_fallback,
    )
    response_text = response or offline_fallback or "Optional language polishing is unavailable."
    if stream:
        print(response_text, flush=True)
    return response_text


def _with_groq_overrides(provider_config, *, model: str | None, api_key: str | None):
    """Apply legacy explicit Groq arguments to the shared immutable config."""
    if not model and not api_key:
        return provider_config
    return replace(
        provider_config,
        groq_api_key=api_key or provider_config.groq_api_key,
        groq_model=_resolve_groq_model(model) if model else provider_config.groq_model,
        provider_order=("groq",),
    )


_chat_history_lock = threading.Lock()
_chat_history = []


def main():
    """Interactive CLI for CogniOS Natural Language Telemetry Query."""
    if len(sys.argv) > 1:
        # if argument given, Cannot access chat history (non-interactive)
        query = " ".join(sys.argv[1:])
        print(f"CogniOS Telemetry Query: '{query}'\n")
        try:
            query_telemetry(query, stream=True)
        except Exception as e:
            print(f"\nError executing query: {e}")
        return

    # interactive prompts can be given
    print("CogniOS Telemetry Query — interactive mode (type 'exit' or Ctrl+C to quit)\n")
    while True:
        try:
            query = input("\n> ").strip()
            if not query:
                continue
            if query.lower() in ("exit", "quit"):
                break
            query_telemetry(query, stream=True)
        except KeyboardInterrupt:
            print("\nExiting.")
            break
        except Exception as e:
            print(f"\nError executing query: {e}")


if __name__ == "__main__":
    main()
