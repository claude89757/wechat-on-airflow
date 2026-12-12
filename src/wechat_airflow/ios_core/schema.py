"""PostgreSQL schema for the isolated native iOS app (`zacks_ios`).

All iOS user identities, rotating refresh tokens, APNs devices, StoreKit 2
entitlements/transactions, subscriptions, playing-date pauses, and push outbox
records live exclusively in `zacks_ios`. Existing Web tables in `zacks` are
never mutated by this schema.
"""

from __future__ import annotations

from typing import Final

IOS_SCHEMA_VERSION: Final = "0.1.0-ios-core"

IOS_SCHEMA_STATEMENTS: Final[tuple[str, ...]] = (
    "CREATE SCHEMA IF NOT EXISTS zacks_ios",
    """
    CREATE TABLE IF NOT EXISTS zacks_ios.schema_versions (
        version text PRIMARY KEY,
        applied_at timestamptz NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS zacks_ios.runtime_control (
        singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
        push_enabled boolean NOT NULL DEFAULT false,
        deployment_commit text NOT NULL DEFAULT 'unknown',
        updated_at timestamptz NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS zacks_ios.users (
        id text PRIMARY KEY,
        apple_sub text UNIQUE,
        status text NOT NULL DEFAULT 'active',
        apple_refresh_token_enc text,
        quiet_hours_start smallint,
        quiet_hours_end smallint,
        weather_gate_enabled boolean NOT NULL DEFAULT true,
        sound_preference text NOT NULL DEFAULT 'pure_rally',
        time_sensitive_enabled boolean NOT NULL DEFAULT true,
        created_at timestamptz NOT NULL,
        last_active_at timestamptz NOT NULL,
        updated_at timestamptz NOT NULL,
        deleted_at timestamptz
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS ios_users_status_idx
        ON zacks_ios.users(status, last_active_at DESC)
    """,
    """
    CREATE TABLE IF NOT EXISTS zacks_ios.refresh_tokens (
        id text PRIMARY KEY,
        user_id text NOT NULL REFERENCES zacks_ios.users(id) ON DELETE CASCADE,
        device_id text NOT NULL,
        token_hash text NOT NULL UNIQUE,
        family_id text NOT NULL,
        replaced_by_hash text,
        replaced_at timestamptz,
        expires_at timestamptz NOT NULL,
        revoked_at timestamptz,
        created_at timestamptz NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS ios_refresh_tokens_user_device_idx
        ON zacks_ios.refresh_tokens(user_id, device_id, revoked_at)
    """,
    """
    CREATE TABLE IF NOT EXISTS zacks_ios.push_devices (
        id text PRIMARY KEY,
        user_id text NOT NULL REFERENCES zacks_ios.users(id) ON DELETE CASCADE,
        device_id text NOT NULL UNIQUE,
        apns_token text NOT NULL,
        apns_environment text NOT NULL DEFAULT 'production',
        app_version text,
        ios_version text,
        notifications_authorized boolean NOT NULL DEFAULT true,
        last_seen_at timestamptz NOT NULL,
        created_at timestamptz NOT NULL,
        updated_at timestamptz NOT NULL,
        revoked_at timestamptz
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS ios_push_devices_user_active_idx
        ON zacks_ios.push_devices(user_id, notifications_authorized)
        WHERE revoked_at IS NULL
    """,
    """
    CREATE TABLE IF NOT EXISTS zacks_ios.entitlements (
        user_id text PRIMARY KEY REFERENCES zacks_ios.users(id) ON DELETE CASCADE,
        tier text NOT NULL DEFAULT 'free',
        source text NOT NULL DEFAULT 'none',
        product_id text,
        original_transaction_id text UNIQUE,
        expires_at timestamptz,
        grace_period_expires_at timestamptz,
        auto_renew_status boolean NOT NULL DEFAULT false,
        environment text,
        updated_at timestamptz NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS zacks_ios.apple_transactions (
        transaction_id text PRIMARY KEY,
        original_transaction_id text NOT NULL,
        user_id text,
        product_id text NOT NULL,
        offer_type smallint,
        offer_identifier text,
        purchase_date timestamptz NOT NULL,
        expires_date timestamptz,
        revocation_date timestamptz,
        raw_jws_sha256 text NOT NULL,
        created_at timestamptz NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS ios_apple_transactions_orig_idx
        ON zacks_ios.apple_transactions(original_transaction_id, created_at DESC)
    """,
    """
    CREATE TABLE IF NOT EXISTS zacks_ios.apple_notification_events (
        notification_uuid text PRIMARY KEY,
        notification_type text NOT NULL,
        subtype text,
        original_transaction_id text,
        signed_date timestamptz,
        processed_at timestamptz,
        status text NOT NULL DEFAULT 'received',
        last_error text,
        created_at timestamptz NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS zacks_ios.subscriptions (
        id text PRIMARY KEY,
        user_id text NOT NULL REFERENCES zacks_ios.users(id) ON DELETE CASCADE,
        venue_ids jsonb NOT NULL,
        start_time text NOT NULL,
        end_time text NOT NULL,
        weekday_mask integer NOT NULL,
        term_code text NOT NULL,
        duration_days integer NOT NULL,
        auto_renew boolean NOT NULL DEFAULT false,
        active_until timestamptz NOT NULL,
        active boolean NOT NULL DEFAULT true,
        paused_by_downgrade boolean NOT NULL DEFAULT false,
        dedupe_key text,
        created_at timestamptz NOT NULL,
        updated_at timestamptz NOT NULL
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS ios_subscriptions_active_dedupe_idx
        ON zacks_ios.subscriptions(user_id, dedupe_key)
        WHERE active AND dedupe_key IS NOT NULL
    """,
    """
    CREATE INDEX IF NOT EXISTS ios_subscriptions_user_active_idx
        ON zacks_ios.subscriptions(user_id, active, active_until)
    """,
    """
    CREATE TABLE IF NOT EXISTS zacks_ios.subscription_venues (
        subscription_id text NOT NULL
            REFERENCES zacks_ios.subscriptions(id) ON DELETE CASCADE,
        venue_id text NOT NULL,
        PRIMARY KEY (subscription_id, venue_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS ios_subscription_venues_venue_idx
        ON zacks_ios.subscription_venues(venue_id, subscription_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS zacks_ios.subscription_generations (
        venue_id text PRIMARY KEY,
        generation bigint NOT NULL DEFAULT 0,
        updated_at timestamptz NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS zacks_ios.notification_date_pauses (
        user_id text NOT NULL REFERENCES zacks_ios.users(id) ON DELETE CASCADE,
        booking_date date NOT NULL,
        paused boolean NOT NULL DEFAULT true,
        updated_at timestamptz NOT NULL,
        PRIMARY KEY (user_id, booking_date)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS zacks_ios.push_outbox (
        id text PRIMARY KEY,
        user_id text NOT NULL,
        device_id text NOT NULL,
        subscription_id text NOT NULL,
        event_key text NOT NULL,
        venue_id text NOT NULL,
        booking_date date NOT NULL,
        slot_start_at timestamptz NOT NULL,
        kind text NOT NULL DEFAULT 'court_alert',
        tier text NOT NULL DEFAULT 'free',
        collapse_id text NOT NULL,
        payload_json jsonb NOT NULL,
        status text NOT NULL DEFAULT 'pending',
        attempt_count integer NOT NULL DEFAULT 0,
        next_attempt_at timestamptz NOT NULL,
        lease_owner text,
        lease_until timestamptz,
        apns_id text,
        apns_status integer,
        apns_reason text,
        last_error text,
        created_at timestamptz NOT NULL,
        updated_at timestamptz NOT NULL,
        submitted_at timestamptz,
        failed_at timestamptz,
        UNIQUE (subscription_id, event_key, device_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS ios_push_outbox_pending_idx
        ON zacks_ios.push_outbox(status, tier, next_attempt_at, created_at)
        WHERE status IN ('pending', 'retry', 'processing')
    """,
    """
    CREATE INDEX IF NOT EXISTS ios_push_outbox_dispatching_idx
        ON zacks_ios.push_outbox(lease_until)
        WHERE status = 'dispatching'
    """,
    """
    CREATE INDEX IF NOT EXISTS ios_push_outbox_user_history_idx
        ON zacks_ios.push_outbox(user_id, kind, status, created_at DESC)
    """,
    """
    CREATE TABLE IF NOT EXISTS zacks_ios.push_daily_claims (
        user_id text NOT NULL,
        shanghai_day date NOT NULL,
        used_count integer NOT NULL DEFAULT 0,
        updated_at timestamptz NOT NULL,
        PRIMARY KEY (user_id, shanghai_day)
    )
    """,
    "ALTER TABLE zacks_ios.users ALTER COLUMN sound_preference SET DEFAULT 'pure_rally'",
    """
    CREATE TABLE IF NOT EXISTS zacks_ios.venue_requests (
        id text PRIMARY KEY,
        city_code text NOT NULL,
        city_name text NOT NULL,
        sport_type text NOT NULL,
        sport_name text NOT NULL,
        venue_name text NOT NULL,
        normalized_key text NOT NULL,
        private_booking_notes text,
        status text NOT NULL DEFAULT 'collected',
        moderation_status text NOT NULL DEFAULT 'pending_review',
        merged_into_id text REFERENCES zacks_ios.venue_requests(id) ON DELETE SET NULL,
        submitted_by_user_id text REFERENCES zacks_ios.users(id) ON DELETE SET NULL,
        latest_update text NOT NULL DEFAULT '',
        timeline_json jsonb NOT NULL DEFAULT '[]'::jsonb,
        vote_count integer NOT NULL DEFAULT 0,
        is_seed boolean NOT NULL DEFAULT false,
        created_at timestamptz NOT NULL,
        updated_at timestamptz NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS ios_venue_requests_public_idx
        ON zacks_ios.venue_requests(moderation_status, status, vote_count DESC, updated_at DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS ios_venue_requests_submitter_idx
        ON zacks_ios.venue_requests(submitted_by_user_id, created_at DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS ios_venue_requests_city_sport_idx
        ON zacks_ios.venue_requests(city_code, sport_type, moderation_status)
    """,
    """
    CREATE TABLE IF NOT EXISTS zacks_ios.venue_request_votes (
        request_id text NOT NULL REFERENCES zacks_ios.venue_requests(id) ON DELETE CASCADE,
        user_id text NOT NULL REFERENCES zacks_ios.users(id) ON DELETE CASCADE,
        created_at timestamptz NOT NULL,
        PRIMARY KEY (request_id, user_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS ios_venue_request_votes_user_idx
        ON zacks_ios.venue_request_votes(user_id, created_at DESC)
    """,
    """
    CREATE TABLE IF NOT EXISTS zacks_ios.venue_request_tags (
        request_id text NOT NULL REFERENCES zacks_ios.venue_requests(id) ON DELETE CASCADE,
        user_id text NOT NULL REFERENCES zacks_ios.users(id) ON DELETE CASCADE,
        tag_code text NOT NULL,
        created_at timestamptz NOT NULL,
        PRIMARY KEY (request_id, user_id, tag_code)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS zacks_ios.venue_request_notes (
        id text PRIMARY KEY,
        request_id text NOT NULL REFERENCES zacks_ios.venue_requests(id) ON DELETE CASCADE,
        user_id text REFERENCES zacks_ios.users(id) ON DELETE SET NULL,
        note_text text NOT NULL,
        created_at timestamptz NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS ios_venue_request_notes_user_idx
        ON zacks_ios.venue_request_notes(user_id, created_at DESC)
    """,
    """
    CREATE TABLE IF NOT EXISTS zacks_ios.venue_request_comments (
        id text PRIMARY KEY,
        request_id text NOT NULL REFERENCES zacks_ios.venue_requests(id) ON DELETE CASCADE,
        user_id text REFERENCES zacks_ios.users(id) ON DELETE SET NULL,
        body text NOT NULL,
        is_official boolean NOT NULL DEFAULT false,
        moderation_status text NOT NULL DEFAULT 'pending_review',
        created_at timestamptz NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS zacks_ios.content_reports (
        id text PRIMARY KEY,
        target_type text NOT NULL,
        target_id text NOT NULL,
        reporter_user_id text REFERENCES zacks_ios.users(id) ON DELETE SET NULL,
        reason text NOT NULL,
        detail text,
        status text NOT NULL DEFAULT 'open',
        created_at timestamptz NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS zacks_ios.user_blocks (
        blocker_user_id text NOT NULL REFERENCES zacks_ios.users(id) ON DELETE CASCADE,
        blocked_user_id text NOT NULL REFERENCES zacks_ios.users(id) ON DELETE CASCADE,
        created_at timestamptz NOT NULL,
        PRIMARY KEY (blocker_user_id, blocked_user_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS zacks_ios.admin_users (
        user_id text PRIMARY KEY REFERENCES zacks_ios.users(id) ON DELETE CASCADE,
        role text NOT NULL DEFAULT 'owner',
        granted_by text NOT NULL DEFAULT 'system',
        created_at timestamptz NOT NULL
    )
    """,
)
