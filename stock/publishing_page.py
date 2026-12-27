"""Streamlit controls for local marketplace publishing batches."""

import subprocess
import sys

import streamlit as st

from library_stats import get_library_stats
from stock.platforms import PUBLISHING_ADAPTERS
from stock.publications import MODERATION, POND5_PILOT, STATUSES, Publishing, UnmanagedCSVError


def show_publishing(root):
    st.header("Publishing")
    platform = st.selectbox("Platform", list(PUBLISHING_ADAPTERS),
                            format_func=lambda key: getattr(PUBLISHING_ADAPTERS[key], "LABEL", key.title()))
    try:
        publish = Publishing(root, platform)
        _show_batch_controls(publish)
    except (OSError, ValueError, TypeError, KeyError) as error:
        st.error(str(error))


def _show_batch_controls(publish):
    state = publish.state()
    batch = publish.batch()
    if batch and publish.prepared_csv:
        records = publish.records(publish.remaining(batch, state))
        counts = publish.counts(records, state, batch)
        exclusions = {}
    else:
        with st.spinner("Reading approved exports…"):
            records = publish.records()
        totals, _ = get_library_stats()
        options = sorted({record["location"]["country"] for record in records.values()
                          if record["location"].get("country")})
        country = st.selectbox("Country", [None, *options], format_func=lambda value: value or "All countries")
        exclusions = {}
        with st.spinner("Checking eligible clips…"):
            counts = publish.counts(records, state, batch, country, exclusions=exclusions)
        scope = country or "All countries"
        pool_label = "Candidates for preparation" if publish.profiles else "Locally eligible for a new batch"
        st.write(f"Library totals · Approved **{totals['approved']}** · Exported **{totals['exported']}**")
        st.write(f"{pool_label} ({scope}) **{counts['eligible']}**")
    st.caption("Recorded for this platform (all countries) · " + " · ".join(
        f"{status.title()} {counts.get(status, 0)}" for status in STATUSES))

    if limit := getattr(publish.adapter, "SUBMISSION_LIMIT", None):
        st.caption(f"Advisory submission limit · {limit}. Check your marketplace dashboard for available slots.")
    if note := getattr(publish.adapter, "PUBLISHING_NOTE", None):
        st.caption(note)

    platform_state = state.get(publish.platform, {})
    if publish.platform == "pond5" and not set(POND5_PILOT.values()) <= {
        row.get("item_id") for row in platform_state.values()
    }:
        with st.expander("Legacy recovery · Register the five Pond5 pilot clips"):
            for name, item_id in POND5_PILOT.items():
                st.text(f"{name} · {item_id}")
            if st.button("Record these five as submitted"):
                publish.register_pond5_pilot()
                st.rerun()

    if batch:
        st.caption("Finish or cancel the current batch before preparing another one.")
        _show_active(publish, state, batch, records)
    else:
        retry = st.checkbox("Prepare a retry batch of returned clips")
        if retry:
            exclusions.clear()
        eligible = (len(publish.eligible(records, state, country=country, retry=True, exclusions=exclusions))
                    if retry else counts["eligible"])
        if retry:
            st.caption(f"Returned clips eligible for retry ({scope}) · {eligible}")
        size = st.number_input("Batch size", min_value=1, max_value=max(eligible, 1),
                               value=min(10, max(eligible, 1)), step=1)
        price_label = getattr(publish.adapter, "PRICE_LABEL", None)
        price = st.text_input(f"{price_label} · optional") if price_label else None
        profile = (st.selectbox("Video profile", list(publish.profiles),
                                format_func=lambda key: publish.profiles[key].name)
                   if publish.profiles else None)
        if st.button("Prepare batch", disabled=not eligible):
            if publish.profiles:
                publish.prepare(size, country=country, retry=retry, profile=profile, progress=_progress())
            else:
                publish.prepare(size, country=country, retry=retry, price=price)
            st.rerun()
    if exclusions:
        with st.expander(f"Excluded clips · {len(exclusions)}"):
            for path, reason in exclusions.items():
                st.text(f"{path.name} · {reason}")

    remaining = publish.remaining(batch, state) if batch else {}
    uploaded = [key for key, entry in platform_state.items()
                if entry["status"] == "uploaded" and key not in remaining]
    if uploaded:
        with st.expander("Confirm submission of previously uploaded clips"):
            keys = st.multiselect("Successfully submitted clips", uploaded,
                                  format_func=lambda key: platform_state[key]["filename"])
            if st.button("Record submission", disabled=not keys):
                publish.submit_uploaded(keys)
                st.rerun()
    moderatable = {key: entry for key, entry in platform_state.items()
                   if entry["status"] in ("submitted", *MODERATION) and key not in remaining}
    if moderatable:
        with st.expander("Update moderation status"):
            outcome_key = f"moderation-outcome:{publish.platform}"

            def reset_outcome():
                st.session_state[outcome_key] = None

            key = st.selectbox("Clip", list(moderatable), key=f"moderation-clip:{publish.platform}",
                               format_func=lambda key: f"{moderatable[key]['filename']} · "
                                                       f"{moderatable[key]['status']}",
                               on_change=reset_outcome)
            status = st.selectbox("Moderation outcome", MODERATION, index=None, format_func=str.title,
                                  key=outcome_key, placeholder="Select an outcome")
            if st.button("Save moderation status", disabled=status is None):
                publish.moderate(key, status)
                st.rerun()


def _progress():
    bar = st.progress(0, text="Preparing marketplace media")

    def update(done, total, message):
        label = f"Clip {done + 1} of {total}" if done < total else f"{total} clips prepared"
        bar.progress(done / total if total else 1.0, text=f"{label} · {message}")

    return update


def _show_active(publish, state, batch, records):
    remaining = publish.remaining(batch, state)
    conflict = False
    try:
        ready = publish.ready(batch, state, records)
    except UnmanagedCSVError as error:
        st.error(str(error))
        conflict = True
        ready = False
    issues = {} if ready else publish.media_issues(
        [publish.root / entry["source"] for entry in remaining.values()])
    batch_id = batch["id"]
    st.subheader(f"Current batch · {len(remaining)} remaining of {len(batch['entries'])}")
    st.text(f"Folder  {publish.folder}")
    media_ready = ready or (publish.profiles and publish.media_ready(batch, state, records))
    if not publish.profiles or publish.prepared_csv:
        st.text(f"CSV     {publish.csv}")
    if publish.profiles:
        if ready:
            st.caption("Local media and CSV prepared. Review metadata and keywords in ESP before submission.")
        elif media_ready and not conflict:
            st.warning("Media prepared. CSV missing or outdated. Regenerate CSV without encoding the clips again.")
        elif not media_ready:
            st.caption("Local media preparation is incomplete or needs attention.")
    can_regenerate = publish.prepared_csv or hasattr(publish.adapter, "upgrade_csv_row")
    disabled = (conflict or not media_ready) if publish.prepared_csv else publish.changed_reviews(remaining, records)
    if remaining and can_regenerate and st.button("Regenerate CSV", disabled=disabled):
        publish.regenerate_csv(batch_id)
        st.rerun()
    if not ready and not media_ready:
        changed = publish.changed_reviews(remaining, records)
        if changed:
            st.warning("An approval or review changed. Record any successful uploads or submissions, "
                       "then cancel and prepare a fresh batch for the rest.")
        elif issues:
            st.warning("Some staged videos failed local media preflight. "
                       "The batch remains available for recording prior successful uploads.")
            for path, reason in issues.items():
                st.text(f"{path.name} · {reason}")
        else:
            st.warning("The batch needs repair or cleanup before use.")
        if unexpected := publish.unexpected_files(remaining):
            st.caption("Other files in the batch folder · " + ", ".join(unexpected))
        if publish.profiles:
            if not batch["cancelled"] and st.button("Retry Prepare Batch", disabled=changed):
                publish.retry_preparation(batch_id, progress=_progress())
                st.rerun()
            if st.button("Resume staging or cleanup"):
                publish.update_batch(batch_id, "resume")
                st.rerun()
        elif st.button("Resume staging or cleanup", disabled=changed or bool(issues)):
            publish.update_batch(batch_id, "resume")
            st.rerun()
    elif ready:
        if st.button("Open folder in Finder", disabled=sys.platform != "darwin"):
            result = subprocess.run(["open", str(publish.folder)], capture_output=True, text=True)
            if result.returncode:
                st.error(result.stderr.strip() or "Finder could not open this folder")
    confirmable = {key: entry for key, entry in remaining.items() if publish.staged(entry)}
    if confirmable:
        states = state.get(publish.platform, {})
        confirmed = st.multiselect(
            "Select files that succeeded on the marketplace",
            list(confirmable),
            format_func=lambda key: f"{remaining[key]['filename']} · "
                                    f"{states.get(key, {}).get('status', 'prepared')}",
            key=f"confirmed-{batch_id}-{len(remaining)}",
        )
        uploaded = any(states.get(key, {}).get("status") != "uploaded" for key in confirmed)
        if st.button("Mark as uploaded", disabled=not uploaded):
            publish.update_batch(batch_id, "uploaded", confirmed)
            st.rerun()
        if st.button("Mark as submitted & clean", disabled=not confirmed):
            publish.update_batch(batch_id, "submitted", confirmed)
            st.rerun()
    if not batch["cancelled"] and st.button("Cancel batch"):
        publish.update_batch(batch_id, "cancel")
        st.rerun()
