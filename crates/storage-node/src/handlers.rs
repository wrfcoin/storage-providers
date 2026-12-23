use axum::{
    body::Bytes,
    extract::{rejection::JsonRejection, Path, Query, State},
    http::StatusCode,
    response::{IntoResponse, Response},
    Json,
};
use base64::Engine;
use serde::{Deserialize, Serialize};
use serde_json::json;
use std::collections::HashMap;
use std::sync::Arc;
use std::time::Instant;
use wrfcoin_data_tiering::{AnalyticsInput, InMemoryMetrics, ProviderInput, StorageSnapshot};
use wrfcoin_storage_common::{
    hashing::{filecoin_content_id, ipfs_content_id, sha256_digest},
    ContentId, Metadata, StorageStats,
};

use crate::error::ApiError;
use crate::state::{AppState, ProviderPosture};

/// Room in a store request for everything but the content: field names, content type and tags.
const REQUEST_OVERHEAD_BYTES: usize = 64 * 1024;

/// The largest `POST /api/store` body that can carry `max_upload` bytes of content. The content
/// travels as base64, four characters for every three bytes.
pub fn max_store_request_bytes(max_upload: usize) -> usize {
    max_upload
        .div_ceil(3)
        .saturating_mul(4)
        .saturating_add(REQUEST_OVERHEAD_BYTES)
}

fn too_large(max_upload: usize) -> Response {
    let status = StatusCode::PAYLOAD_TOO_LARGE;
    let body = json!({
        "error": format!("the upload is too large: this node takes at most {max_upload} bytes of content per upload"),
        "status": status.as_u16(),
        "max_upload_bytes": max_upload,
    });
    (status, Json(body)).into_response()
}

#[derive(Deserialize)]
pub struct StoreRequest {
    /// Base64-encoded content to store
    pub data: String,
    /// Content type (MIME type)
    pub content_type: String,
    /// Optional provider to use; defaults to configured default
    pub provider: Option<String>,
    /// Optional metadata tags
    pub tags: Option<HashMap<String, String>>,
}

#[derive(Serialize)]
pub struct StoreResponse {
    pub content_id: ContentId,
    pub provider: String,
    pub timestamp: u64,
    pub size: u64,
}

#[derive(Deserialize)]
pub struct RetrieveQuery {
    /// Optional provider hint (in case content was stored with a specific provider)
    pub provider: Option<String>,
}

#[derive(Serialize)]
pub struct HealthResponse {
    pub status: String,
    pub providers: Vec<ProviderHealth>,
    pub timestamp: u64,
}

#[derive(Serialize)]
pub struct ProviderHealth {
    pub name: String,
    pub healthy: Option<bool>,
    pub posture: String,
    pub latency_ms: Option<u64>,
    pub message: Option<String>,
}

#[derive(Serialize)]
pub struct StatsResponse {
    pub remote_pinning_enabled: bool,
    pub providers: Vec<ProviderStatsEntry>,
    pub timestamp: u64,
}

#[derive(Serialize)]
pub struct ProviderStatsEntry {
    pub posture: String,
    pub healthy: Option<bool>,
    pub name: String,
    pub stats: StorageStats,
}

/// GET /health - Check daemon and all provider health status
pub async fn health_check(
    State(app_state): State<Arc<AppState>>,
) -> Result<(StatusCode, Json<HealthResponse>), ApiError> {
    let mut providers = Vec::new();
    let mut overall_healthy = true;
    for (name, posture) in app_state.provider_postures() {
        let (healthy, latency_ms, message) = if posture == ProviderPosture::Active {
            let health = app_state.get_provider(&name)?.health_check().await;
            match health {
                Ok(h) => (Some(h.healthy), h.latency_ms, h.message),
                Err(_) => (Some(false), None, Some("probe failed".into())),
            }
        } else {
            (None, None, Some(posture.label().into()))
        };
        if (posture == ProviderPosture::Active && healthy != Some(true))
            || matches!(posture, ProviderPosture::Misconfigured(_))
        {
            overall_healthy = false;
        }
        providers.push(ProviderHealth {
            name,
            posture: posture.label().into(),
            healthy,
            latency_ms,
            message,
        });
    }
    Ok((
        if overall_healthy {
            StatusCode::OK
        } else {
            StatusCode::SERVICE_UNAVAILABLE
        },
        Json(HealthResponse {
            status: if overall_healthy {
                "healthy"
            } else {
                "degraded"
            }
            .into(),
            providers,
            timestamp: std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_secs(),
        }),
    ))
}

/// GET /stats - Get aggregate statistics for all providers
pub async fn stats(
    State(app_state): State<Arc<AppState>>,
) -> Result<Json<StatsResponse>, ApiError> {
    let mut providers = Vec::new();

    for (name, posture) in app_state.provider_postures() {
        let stats = if posture == ProviderPosture::Active {
            app_state.get_provider(&name)?.stats().await?
        } else {
            StorageStats::default()
        };
        providers.push(ProviderStatsEntry {
            name,
            posture: posture.label().into(),
            healthy: None,
            stats,
        });
    }

    Ok(Json(StatsResponse {
        remote_pinning_enabled: app_state.remote_pinning_enabled,
        providers,
        timestamp: std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_secs(),
    }))
}

/// POST /api/store - Store data with metadata
///
/// Request body (JSON):
/// ```json
/// {
///   "data": "<base64-encoded bytes>",
///   "content_type": "application/json",
///   "provider": "ipfs",
///   "tags": {"key": "value"}
/// }
/// ```
///
/// More than `max_upload` bytes of content is refused with 413, which names the limit.
pub async fn store(
    max_upload: usize,
    State(app_state): State<Arc<AppState>>,
    Query(query): Query<RetrieveQuery>,
    body: Result<Json<StoreRequest>, JsonRejection>,
) -> Response {
    let mut req = match body {
        Ok(Json(req)) => req,
        Err(rejection) if rejection.status() == StatusCode::PAYLOAD_TOO_LARGE => {
            return too_large(max_upload)
        }
        Err(rejection) => return rejection.into_response(),
    };
    // Taken out of the request, so the encoded copy is freed before the content is stored.
    let encoded = std::mem::take(&mut req.data);
    let data = match base64::engine::general_purpose::STANDARD.decode(&encoded) {
        Ok(data) => data,
        Err(e) => {
            return ApiError(wrfcoin_storage_common::error::StorageError::InvalidData(
                format!("Invalid base64 encoding: {e}"),
            ))
            .into_response()
        }
    };
    drop(encoded);
    if data.len() > max_upload {
        return too_large(max_upload);
    }
    store_content(&app_state, &query, req, data)
        .await
        .into_response()
}

async fn store_content(
    app_state: &AppState,
    query: &RetrieveQuery,
    req: StoreRequest,
    data: Vec<u8>,
) -> Result<(StatusCode, Json<StoreResponse>), ApiError> {
    // Determine which provider to use
    let provider_name = query
        .provider
        .as_deref()
        .or(req.provider.as_deref())
        .unwrap_or(app_state.default_provider_name());

    let provider = app_state.get_provider(provider_name)?;

    // Create metadata
    let mut tags = req.tags.unwrap_or_default();
    tags.insert("stored_via".to_string(), "storage-node".to_string());

    let metadata = Metadata {
        content_type: req.content_type.clone(),
        size: data.len() as u64,
        timestamp: std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_secs(),
        tags,
    };

    // Store data
    let result = provider.store(&data, &metadata).await;
    app_state.record_store(provider_name, result.is_ok().then_some(metadata.size));
    let content_id = result?;

    tracing::info!(
        "Stored {} bytes via {} provider: {}",
        data.len(),
        provider_name,
        content_id
    );

    Ok((
        StatusCode::CREATED,
        Json(StoreResponse {
            provider: content_id.provider.clone(),
            content_id,
            timestamp: metadata.timestamp,
            size: metadata.size,
        }),
    ))
}

/// GET /api/retrieve/:id - Retrieve stored data by content ID
///
/// URL parameters:
/// - `id`: Content ID in format "provider:hash" (e.g., "ipfs:QmXxxx")
///
/// Query parameters:
/// - `provider` (optional): Storage provider hint
pub async fn retrieve(
    State(app_state): State<Arc<AppState>>,
    Path(id): Path<String>,
    Query(query): Query<RetrieveQuery>,
) -> Result<(StatusCode, Bytes), ApiError> {
    // Parse content ID
    let content_id = parse_content_id(&id)?;

    // Try to retrieve from specified provider or use default
    let provider_name = query.provider.as_deref().unwrap_or(&content_id.provider);
    let provider = app_state.get_provider(provider_name)?;

    let started = Instant::now();
    let retrieved = provider.retrieve(&content_id).await;
    let latency = started.elapsed();

    // Verify CID matches retrieved data
    let result = match retrieved {
        Ok(data) => verify_content_id(&content_id, &data).map(|()| data),
        Err(error) => Err(error.into()),
    };
    app_state.record_retrieval(provider_name, result.is_ok(), latency);
    let data = result?;

    tracing::info!(
        "Retrieved {} bytes for content ID: {}",
        data.len(),
        content_id
    );

    Ok((StatusCode::OK, Bytes::from(data)))
}

/// DELETE /api/delete/:id - Delete stored data by content ID
///
/// URL parameters:
/// - `id`: Content ID in format "provider:hash"
pub async fn delete(
    State(app_state): State<Arc<AppState>>,
    Path(id): Path<String>,
) -> Result<Json<serde_json::Value>, ApiError> {
    let content_id = parse_content_id(&id)?;
    let provider = app_state.get_provider(&content_id.provider)?;

    provider.delete(&content_id).await?;

    tracing::info!("Deleted content ID: {}", content_id);

    Ok(Json(json!({
        "status": "deleted",
        "content_id": content_id.to_string(),
        "timestamp": std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_secs(),
    })))
}

/// GET /api/exists/:id - Check whether content exists
///
/// URL parameters:
/// - `id`: Content ID in format "provider:hash"
pub async fn exists(
    State(app_state): State<Arc<AppState>>,
    Path(id): Path<String>,
) -> Result<Json<serde_json::Value>, ApiError> {
    let content_id = parse_content_id(&id)?;
    let provider = app_state.get_provider(&content_id.provider)?;

    let exists = provider.exists(&content_id).await?;

    Ok(Json(json!({
        "content_id": content_id.to_string(),
        "exists": exists,
        "timestamp": std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_secs(),
    })))
}

/// Parse content ID from "provider:hash" format
fn parse_content_id(id: &str) -> Result<ContentId, ApiError> {
    match id.split_once(':') {
        Some((provider, hash)) => {
            if provider.is_empty() || hash.is_empty() {
                return Err(ApiError(
                    wrfcoin_storage_common::error::StorageError::InvalidData(
                        "Content ID must be in format 'provider:hash'".to_string(),
                    ),
                ));
            }
            Ok(ContentId {
                provider: provider.to_string(),
                hash: hash.to_string(),
            })
        }
        None => Err(ApiError(
            wrfcoin_storage_common::error::StorageError::InvalidData(
                "Content ID must be in format 'provider:hash'".to_string(),
            ),
        )),
    }
}

/// Verify that retrieved data matches the expected content ID
fn verify_content_id(expected: &ContentId, data: &[u8]) -> Result<(), ApiError> {
    // Kubo verifies the content-addressed blocks it returns. Its CID may encode
    // dag-pb/UnixFS or raw blocks; a locally invented raw SHA-256 CID is not equivalent.
    if expected.provider == "ipfs" {
        return Ok(());
    }
    let computed = match expected.provider.as_str() {
        "ipfs" => ipfs_content_id(data),
        "filecoin" => filecoin_content_id(data),
        "arweave" => {
            // For Arweave, verify using SHA-256 hex encoding
            let digest = sha256_digest(data);
            ContentId {
                provider: "arweave".to_string(),
                hash: format!("0x{}", hex::encode(digest)),
            }
        }
        _ => {
            // For unknown providers, we can't verify
            return Ok(());
        }
    };

    if computed.hash == expected.hash {
        Ok(())
    } else {
        Err(ApiError(
            wrfcoin_storage_common::error::StorageError::InvalidData(format!(
                "CID mismatch: expected {}, computed {}",
                expected.hash, computed.hash
            )),
        ))
    }
}

// ── Cost estimator handlers ────────────────────────────────────────────────────

#[derive(Deserialize)]
pub struct CostEstimateQuery {
    /// Payload size in bytes.
    pub size_bytes: u64,
    /// Storage duration in seconds (default: 86400 = 1 day).
    pub duration_secs: Option<u64>,
}

#[derive(Deserialize)]
pub struct CheapestQuery {
    /// Payload size in bytes.
    pub size_bytes: u64,
    /// Storage duration in seconds (default: 86400 = 1 day).
    pub duration_secs: Option<u64>,
    /// Optional maximum total-cost budget in the estimate's currency.
    pub max_budget: Option<f64>,
}

/// GET /api/cost/estimate?size_bytes=N&duration_secs=N
///
/// Returns cost estimates for all configured providers, sorted cheapest-first
/// by `total_cost`.  Providers that share the same currency are directly
/// comparable; cross-currency entries are omitted from the sorted result.
pub async fn cost_estimate(
    State(app_state): State<Arc<AppState>>,
    Query(q): Query<CostEstimateQuery>,
) -> Result<Json<serde_json::Value>, ApiError> {
    let duration_secs = q.duration_secs.unwrap_or(86_400);
    let ranked = app_state
        .cost_estimator
        .compare(q.size_bytes, duration_secs)
        .await;

    let estimates: Vec<serde_json::Value> = ranked
        .into_iter()
        .map(|(_, est)| serde_json::to_value(&est).unwrap_or(json!(null)))
        .collect();

    Ok(Json(json!({
        "estimate_only": true,
        "size_bytes": q.size_bytes,
        "duration_secs": duration_secs,
        "estimates": estimates,
        "timestamp": std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_secs(),
    })))
}

/// GET /api/cost/cheapest?size_bytes=N&duration_secs=N&max_budget=N
///
/// Returns the cheapest healthy provider for the requested size and duration,
/// subject to an optional `max_budget` ceiling.  Returns 404 when no provider
/// passes the health and budget constraints.
pub async fn cost_cheapest(
    State(app_state): State<Arc<AppState>>,
    Query(q): Query<CheapestQuery>,
) -> Result<Json<serde_json::Value>, ApiError> {
    let duration_secs = q.duration_secs.unwrap_or(86_400);

    // Build a health map from current provider health checks.
    let provider_names: Vec<String> = app_state
        .provider_names()
        .into_iter()
        .map(String::from)
        .collect();
    let mut health_map: HashMap<String, bool> = HashMap::new();
    for name in &provider_names {
        if app_state.provider_postures().get(name) != Some(&ProviderPosture::Active) {
            continue;
        }
        if let Ok(provider) = app_state.get_provider(name) {
            let healthy = provider
                .health_check()
                .await
                .map(|h| h.healthy)
                .unwrap_or(false);
            health_map.insert(name.clone(), healthy);
        }
    }

    let result = app_state
        .cost_estimator
        .cheapest_provider(q.size_bytes, duration_secs, &health_map, q.max_budget)
        .await;

    match result {
        Some(est) => Ok(Json(json!({
            "estimate_only": true,
        "size_bytes": q.size_bytes,
            "duration_secs": duration_secs,
            "cheapest": serde_json::to_value(&est).unwrap_or(json!(null)),
            "timestamp": std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_secs(),
        }))),
        None => Err(ApiError(
            wrfcoin_storage_common::error::StorageError::ProviderError(
                "No healthy provider found within budget constraints".to_string(),
            ),
        )),
    }
}

// ── Analytics handlers ─────────────────────────────────────────────────────────

/// GET /api/analytics/snapshot
///
/// Builds a `StorageSnapshot` from current in-memory metrics and returns it as
/// JSON.  The snapshot is also pushed onto the ring-buffer history (capacity 60).
pub async fn analytics_snapshot(
    State(app_state): State<Arc<AppState>>,
) -> Result<Json<StorageSnapshot>, ApiError> {
    let provider_names: Vec<String> = app_state
        .provider_names()
        .into_iter()
        .map(String::from)
        .collect();

    // Phase 1 — async: get provider health (no Mutex locks held across await).
    let mut health_map: HashMap<String, bool> = HashMap::new();
    for name in &provider_names {
        if app_state.provider_postures().get(name) != Some(&ProviderPosture::Active) {
            continue;
        }
        if let Ok(provider) = app_state.get_provider(name) {
            let healthy = provider
                .health_check()
                .await
                .map(|h| h.healthy)
                .unwrap_or(false);
            health_map.insert(name.clone(), healthy);
        }
    }

    // Phase 2 — sync: collect cloned stats (lock acquired + released immediately).
    let stats_clones: Vec<StorageStats> = {
        let stats_map = app_state.provider_stats.lock().unwrap();
        provider_names
            .iter()
            .map(|name| stats_map.get(name.as_str()).cloned().unwrap_or_default())
            .collect()
    };

    // Collect Arc<InMemoryMetrics> — no lock needed (provider_metrics is Arc<HashMap>).
    let metrics_arcs: Vec<Arc<InMemoryMetrics>> = provider_names
        .iter()
        .map(|name| {
            app_state
                .provider_metrics
                .get(name.as_str())
                .cloned()
                .unwrap_or_else(|| Arc::new(InMemoryMetrics::new()))
        })
        .collect();

    // Phase 3 — sync: build AnalyticsInput and take snapshot (no await).
    let snap = {
        let budget = app_state.budget.lock().unwrap();
        let domain_index = app_state.domain_index.lock().unwrap();
        let failover = app_state.failover_metrics.lock().unwrap();

        let provider_inputs: Vec<ProviderInput<'_>> = provider_names
            .iter()
            .enumerate()
            .map(|(i, name)| ProviderInput {
                name: name.as_str(),
                healthy: health_map.get(name.as_str()).copied().unwrap_or(false),
                stats: &stats_clones[i],
                metrics: &metrics_arcs[i],
                // Nothing measures what a provider charged.
                cost_to_date: None,
            })
            .collect();

        let input = AnalyticsInput {
            providers: provider_inputs,
            budget: &budget,
            tiering_config: &app_state.tiering_config,
            domain_index: &domain_index,
            sla_statuses: &[],
            failover: &failover,
            tier_bytes: None,
            domain_bytes: None,
            timestamp: 0,
        };

        app_state.analytics.lock().unwrap().snapshot(&input)
    };

    Ok(Json(snap))
}

/// GET /api/analytics/history
///
/// Returns the full ring-buffer of past snapshots (up to 60 entries, oldest
/// first) as a JSON array.
pub async fn analytics_history(
    State(app_state): State<Arc<AppState>>,
) -> Result<Json<serde_json::Value>, ApiError> {
    let history: Vec<StorageSnapshot> = app_state
        .analytics
        .lock()
        .unwrap()
        .history()
        .iter()
        .cloned()
        .collect();

    Ok(Json(json!({
        "count": history.len(),
        "snapshots": history,
        "timestamp": std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_secs(),
    })))
}
