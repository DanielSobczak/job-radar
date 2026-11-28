"""Duplicate Posting detection: one role posted once per city by the same company.

Pure logic lives here (grouping and Primary Posting choice). The Store loads
protection data and persists the result; the Run calls ``collapse_candidates``.
"""
from __future__ import annotations

import html
import logging
import re
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Any, Iterable

from src.models import CandidateJob
from src.prefilter import _any_match, _compile_patterns

logger = logging.getLogger(__name__)

SIMILARITY_THRESHOLD = 0.95
DUPLICATE_REASON = "Duplicate Posting"

_TITLE_SEPARATOR = " - "
_TAG_RE = re.compile(r"<[^>]*>")


def split_title(title: str) -> tuple[str, str | None]:
    """Split a title into (base, trailing segment), dropping one trailing " - ..." segment.

    The segment is where companies put the city. Whitespace is collapsed and
    case is kept so the segment can be shown. A title without a segment
    returns None for it.
    """
    collapsed = " ".join((title or "").split())
    base, sep, segment = collapsed.rpartition(_TITLE_SEPARATOR)
    if not sep or not base or not segment:
        return collapsed, None
    return base, segment


def title_keys(title: str) -> frozenset[str]:
    """Normalised titles a posting can be compared as: with and without its trailing segment."""
    base, segment = split_title(title)
    keys = {base.casefold()}
    if segment is not None:
        keys.add(f"{base}{_TITLE_SEPARATOR}{segment}".casefold())
    return frozenset(keys)


def location_label(title: str, location: str) -> str:
    """The dropped title segment when the title has one, otherwise the location field."""
    _, segment = split_title(title)
    return segment if segment is not None else (location or "")


def description_words(description: str) -> list[str]:
    """Description as comparable words: entities unescaped, then tags removed, case folded.

    Unescape comes first because some providers (Greenhouse) store the HTML escaped.
    """
    text = _TAG_RE.sub(" ", html.unescape(description or ""))
    return text.casefold().split()


def descriptions_similar(a: list[str], b: list[str]) -> bool:
    if not a or not b:
        return False
    matcher = SequenceMatcher(None, a, b, autojunk=False)
    if matcher.real_quick_ratio() < SIMILARITY_THRESHOLD or matcher.quick_ratio() < SIMILARITY_THRESHOLD:
        return False
    return matcher.ratio() >= SIMILARITY_THRESHOLD


@dataclass
class Member:
    """A posting taking part in grouping."""

    id: int
    ats_platform: str
    company_slug: str
    title: str
    location: str
    description: str
    first_seen_at: str
    fit_score: int | None = None
    # Tracked posting or manual import: wins the Primary choice, never dismissed.
    protected: bool = False
    # Whether this member may become a Duplicate Posting.
    dismissable: bool = True
    words: list[str] = field(default_factory=list, repr=False)


@dataclass
class DuplicateGroup:
    primary: Member
    duplicates: list[Member]


def _group_members(members: list[Member]) -> list[list[Member]]:
    """Group members of the same role. A member joins a group by matching one member in it."""
    parent = list(range(len(members)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    by_key: dict[tuple[str, str, str], list[int]] = {}
    for i, member in enumerate(members):
        member.words = description_words(member.description)
        if not member.words:
            continue  # no description, never matches
        for key in title_keys(member.title):
            bucket = by_key.setdefault((member.ats_platform, member.company_slug, key), [])
            for j in bucket:
                if find(i) != find(j) and descriptions_similar(member.words, members[j].words):
                    parent[find(i)] = find(j)
            bucket.append(i)

    groups: dict[int, list[Member]] = {}
    for i, member in enumerate(members):
        groups.setdefault(find(i), []).append(member)
    return [g for g in groups.values() if len(g) > 1]


def choose_primary(
    group: list[Member],
    location_patterns: list[re.Pattern[str]],
    remote_patterns: list[re.Pattern[str]],
) -> Member:
    """The first rule that tells members apart decides.

    Tracked or manual (highest fit among them), then highest fit score (scored
    beats unscored), then location match, remote match, earliest first seen,
    lowest id.
    """

    def rank(member: Member):
        _, segment = split_title(member.title)
        places = [p for p in (member.location, segment) if p]
        return (
            not member.protected,
            -(member.fit_score if member.fit_score is not None else -1),
            not any(_any_match(location_patterns, p) for p in places),
            not any(_any_match(remote_patterns, p) for p in places),
            member.first_seen_at,
            member.id,
        )

    return min(group, key=rank)


def find_duplicate_groups(
    members: Iterable[Member],
    keywords_config: dict[str, Any],
) -> list[DuplicateGroup]:
    location_patterns = _compile_patterns(keywords_config.get("location_patterns", []))
    remote_patterns = _compile_patterns(keywords_config.get("remote_patterns", []))
    result = []
    for group in _group_members(list(members)):
        primary = choose_primary(group, location_patterns, remote_patterns)
        duplicates = [m for m in group if m is not primary and m.dismissable]
        if duplicates:
            result.append(DuplicateGroup(primary=primary, duplicates=duplicates))
    return result


@dataclass
class CollapseResult:
    candidates: list[CandidateJob]
    among_candidates: int = 0
    among_saved: int = 0


def collapse_candidates(
    candidates: list[CandidateJob],
    store: Any,
    keywords_config: dict[str, Any],
) -> CollapseResult:
    """Mark Duplicate Postings among a Run's candidates and saved postings.

    Returns the candidates still to score. Saved Duplicate Postings are collapsed even when there
    are no candidates.
    """
    info = store.get_duplicate_member_info([c.db_id for c in candidates]) if candidates else {}
    members: dict[int, Member] = {}
    for row in store.get_saved_group_members({(c.ats_platform, c.company_slug) for c in candidates}):
        members[row["id"]] = Member(
            id=row["id"],
            ats_platform=row["ats_platform"],
            company_slug=row["company_slug"],
            title=row["title"],
            location=row["location"] or "",
            description=row["description"] or "",
            first_seen_at=row["first_seen_at"] or "",
            fit_score=row["fit_score"],
            protected=bool(row["protected"]),
            dismissable=row["status"] in ("new", "scored") and not row["protected"],
        )
    for c in candidates:
        protected = bool(info.get(c.db_id, {}).get("protected"))
        members[c.db_id] = Member(
            id=c.db_id,
            ats_platform=c.ats_platform,
            company_slug=c.company_slug,
            title=c.title,
            location=c.location,
            description=c.description,
            first_seen_at=c.first_seen_at,
            fit_score=info.get(c.db_id, {}).get("fit_score"),
            protected=protected,
            dismissable=not protected,
        )

    if len(members) < 2:
        return CollapseResult(candidates)

    candidate_ids = {c.db_id for c in candidates}
    dismissed_ids: set[int] = set()
    for group in find_duplicate_groups(members.values(), keywords_config):
        if store.mark_duplicate_postings(group.primary.id, [m.id for m in group.duplicates]):
            dismissed_ids.update(m.id for m in group.duplicates)

    remaining = [c for c in candidates if c.db_id not in dismissed_ids]
    among_candidates = len(dismissed_ids & candidate_ids)
    return CollapseResult(remaining, among_candidates, len(dismissed_ids) - among_candidates)
