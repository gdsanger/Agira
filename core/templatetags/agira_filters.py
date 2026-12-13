"""Custom template filters for Agira."""
from django import template
from django.utils.html import escape
from django.utils.safestring import mark_safe
from core.utils.html_sanitization import (
    convert_markdown_to_html,
    sanitize_html,
)
from core.services.comments.mentions import MENTION_PATTERN

register = template.Library()


@register.filter
def filesize(bytes_value):
    """
    Format file size in human-readable format.
    
    Args:
        bytes_value: File size in bytes
        
    Returns:
        Formatted string (e.g., "1.5 MB", "256 KB", "42 B")
    """
    try:
        bytes_value = int(bytes_value)
    except (ValueError, TypeError):
        return "0 B"
    
    if bytes_value < 1024:
        return f"{bytes_value} B"
    elif bytes_value < 1048576:  # 1024 * 1024
        return f"{bytes_value / 1024:.1f} KB"
    elif bytes_value < 1073741824:  # 1024 * 1024 * 1024
        return f"{bytes_value / 1048576:.1f} MB"
    else:
        return f"{bytes_value / 1073741824:.1f} GB"


@register.filter
def render_markdown(text):
    """
    Render Markdown text to HTML with sanitization.
    
    Args:
        text: Markdown-formatted text
        
    Returns:
        Safe HTML string
    """
    return convert_markdown_to_html(text)


@register.filter
def render_mentions(text):
    """
    Escape plain-text comment body and render structured @mention tokens
    (@[Display Name](user:<id>)) as highlighted, non-editable mention spans.

    Args:
        text: Plain-text comment body, possibly containing mention tokens

    Returns:
        Safe HTML string with mentions rendered as <span class="mention"> tags
        and all other content HTML-escaped.
    """
    if not text:
        return ""

    def replace(match):
        # match.group("name") is already HTML-escaped (matched against the
        # pre-escaped text below) - escaping it again would double-encode
        # entities such as "&#x27;" into "&amp;#x27;".
        return (
            f'<span class="mention" data-user-id="{match.group("id")}">'
            f'@{match.group("name")}</span>'
        )

    escaped = escape(text)
    # Re-run the mention pattern against the escaped text: escape() does not
    # alter '@[', ']', '(', ')', ':' or digits, so token boundaries survive.
    rendered = MENTION_PATTERN.sub(replace, escaped)
    return mark_safe(rendered)


@register.filter
def safe_html(text):
    """
    Sanitize HTML content to prevent XSS attacks while preserving formatting.
    
    Args:
        text: HTML-formatted text
        
    Returns:
        Safe HTML string with dangerous elements stripped
    """
    return sanitize_html(text)


@register.filter
def trim(text):
    """
    Remove leading and trailing whitespace from text.
    
    Args:
        text: Text string to trim
        
    Returns:
        Trimmed string or empty string if input is None
    """
    if text is None:
        return ""
    return str(text).strip()


@register.filter
def release_status_badge_class(status):
    """
    Get Bootstrap badge class for release status.
    
    Args:
        status: Release status value from the database (e.g., 'Planned', 'Working', 'Closed').
                For the Release model, the internal value and display value are the same.
        
    Returns:
        Bootstrap badge class (e.g., 'bg-info', 'bg-warning', 'bg-success')
    """
    status_colors = {
        'Planned': 'bg-info',      # Blue - informational/planned
        'Working': 'bg-warning',   # Yellow - in progress
        'Closed': 'bg-success',    # Green - completed
    }
    return status_colors.get(status, 'bg-secondary')  # Default to secondary if unknown


@register.filter
def lookup(dictionary, key):
    """
    Lookup a key in a dictionary.
    
    Args:
        dictionary: Dictionary to lookup
        key: Key to lookup
        
    Returns:
        Value for the key or empty list if not found
    """
    if dictionary is None:
        return []
    return dictionary.get(key, [])



_CRITERION_ICONS = {'met': '✅', 'not_met': '❌', 'accepted_deviation': '⚠️'}
_CRITERION_LABELS = {
    'met': 'erfüllt',
    'not_met': 'nicht erfüllt',
    'accepted_deviation': 'begründete Abweichung',
}


@register.filter
def review_report_markdown(raw):
    """Render a stored review verdict (raw JSON answer) as readable Markdown.

    Falls back to the unchanged text when it is not a parsable verdict, so
    already formatted reports (or free text) are shown as before.
    """
    if not raw:
        return ''
    from core.services.claude_queue.review import parse_review_verdict

    try:
        verdict = parse_review_verdict(raw)
    except Exception:  # noqa: BLE001 — display only, never break the page
        return raw
    if verdict.is_unclear:
        return raw

    lines = []
    if verdict.summary:
        lines += ['### Zusammenfassung', '', verdict.summary, '']
    if verdict.criteria:
        lines += ['### Kriterien', '']
        for c in verdict.criteria:
            icon = _CRITERION_ICONS.get(c.status, '•')
            label = _CRITERION_LABELS.get(c.status, c.status)
            lines.append(f'- {icon} **{c.text}** — _{label}_')
            if c.evidence:
                lines.append(f'  \n  {c.evidence}')
        lines.append('')
    for heading, items in (
        ('Abweichungen', verdict.deviations),
        ('Hinweise (nicht blockierend)', verdict.hints),
    ):
        if items:
            lines += [f'### {heading}', '']
            for d in items:
                sev = f' ({d.severity})' if d.severity else ''
                lines.append(f'- **{d.title}**{sev}')
                if d.description:
                    lines.append(f'  \n  {d.description}')
                if d.criterion:
                    lines.append(f'  \n  _Kriterium: {d.criterion}_')
            lines.append('')
    return '\n'.join(lines).strip()


@register.filter
def agent_state(item):
    """Derived agent-queue badge of an item (``None`` = no badge)."""
    from core.services.claude_queue.item_state import derive_item_agent_state

    return derive_item_agent_state(item)


@register.filter
def uri_host(uri):
    """Hostname (with port, if any) of a URI — shown on the OAuth consent page."""
    from urllib.parse import urlsplit

    return urlsplit(uri or '').netloc
