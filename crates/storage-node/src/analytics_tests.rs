//! The analytics numbers, driven through the real router with a fake provider.

use std::collections::HashMap;
use std::sync::Arc;

use async_trait::async_trait;
use base64::Engine;
use serde_json::{json, Value};
use wrfcoin_storage_common::error::StorageError;
use wrfcoin_storage_common::traits::StorageProvider;
use wrfcoin_storage_common::{ContentId, HealthStatus, Metadata, StorageStats};

use crate::state::AppState;

/// Stores nothing: a payload of `fail` is refused, and the hash asked for picks the answer.
struct Fake(&'static str);

#[async_trait]
impl StorageProvider for Fake {
    async fn store(&self, data: &[u8], _: &Metadata) -> Result<ContentId, StorageError> {
        if data == b"fail" {
            return Err(StorageError::ProviderError("refused".into()));
        }
        Ok(ContentId {
            provider: self.0.into(),
            hash: "good".into(),
        })
    }
    async fn retrieve(&self, id: &ContentId) -> Result<Vec<u8>, StorageError> {
        match id.hash.as_str() {
            "missing" => Err(StorageError::ProviderError("gone".into())),
            _ => Ok(b"hello".to_vec()),
        }
    }
    async fn exists(&self, _: &ContentId) -> Result<bool, StorageError> {
        Ok(true)
    }
    async fn delete(&self, _: &ContentId) -> Result<(), StorageError> {
        Ok(())
    }
    async fn health_check(&self) -> Result<HealthStatus, StorageError> {
        Err(StorageError::ProviderError("not probed here".into()))
    }
    async fn stats(&self) -> Result<StorageStats, StorageError> {
        Ok(StorageStats::default())
    }
}

struct Node {
    url: String,
    http: reqwest::Client,
    server: tokio::task::JoinHandle<()>,
}

impl Drop for Node {
    fn drop(&mut self) {
        self.server.abort();
    }
}

impl Node {
    /// `ipfs` (the default) and `arweave`, both fake, behind the router the binary serves.
    async fn start() -> Self {
        let mut providers: HashMap<String, Box<dyn StorageProvider>> = HashMap::new();
        for name in ["ipfs", "arweave"] {
            providers.insert(name.into(), Box::new(Fake(name)));
        }
        let state = AppState::from_providers(false, providers, "ipfs".into()).unwrap();
        let app = crate::build_router(Arc::new(state), Arc::new(prometheus::Registry::new()), 1024);
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!("http://{}", listener.local_addr().unwrap());
        let server = tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
        Self {
            url,
            http: reqwest::Client::new(),
            server,
        }
    }

    async fn store(&self, provider: &str, data: &[u8]) -> u16 {
        let data = base64::engine::general_purpose::STANDARD.encode(data);
        self.store_raw(provider, &data).await
    }

    async fn store_raw(&self, provider: &str, data: &str) -> u16 {
        self.http
            .post(format!("{}/api/store", self.url))
            .json(&json!({"data": data, "content_type": "text/plain", "provider": provider}))
            .send()
            .await
            .unwrap()
            .status()
            .as_u16()
    }

    async fn get(&self, path: &str) -> u16 {
        let url = format!("{}{path}", self.url);
        self.http.get(url).send().await.unwrap().status().as_u16()
    }

    async fn snapshot(&self) -> Value {
        let url = format!("{}/api/analytics/snapshot", self.url);
        self.http
            .get(url)
            .send()
            .await
            .unwrap()
            .json()
            .await
            .unwrap()
    }
}

fn provider(snapshot: &Value, name: &str) -> Value {
    let all = snapshot["providers"].as_array().unwrap();
    all.iter().find(|p| p["name"] == name).unwrap().clone()
}

/// objects stored, bytes stored, failed stores, objects retrieved, failed retrievals
fn counts(snapshot: &Value, name: &str) -> [Value; 5] {
    let p = provider(snapshot, name);
    [
        "objects_stored",
        "bytes_stored",
        "store_failures",
        "objects_retrieved",
        "retrieval_failures",
    ]
    .map(|key| p[key].clone())
}

#[tokio::test]
async fn each_finished_operation_is_counted_once() {
    let node = Node::start().await;
    assert_eq!(counts(&node.snapshot().await, "ipfs"), [0, 0, 0, 0, 0]);

    assert_eq!(node.store("ipfs", b"hello").await, 201);
    assert_eq!(counts(&node.snapshot().await, "ipfs"), [1, 5, 0, 0, 0]);
    assert_eq!(node.store("ipfs", b"four").await, 201);
    assert_eq!(counts(&node.snapshot().await, "ipfs"), [2, 9, 0, 0, 0]);
    assert!(node.store("ipfs", b"fail").await >= 400);
    assert_eq!(counts(&node.snapshot().await, "ipfs"), [2, 9, 1, 0, 0]);

    assert_eq!(node.get("/api/retrieve/ipfs:good").await, 200);
    assert_eq!(counts(&node.snapshot().await, "ipfs"), [2, 9, 1, 1, 0]);
    assert!(node.get("/api/retrieve/ipfs:missing").await >= 400);
    let last = node.snapshot().await;
    assert_eq!(counts(&last, "ipfs"), [2, 9, 1, 1, 1]);
    let rate = provider(&last, "ipfs")["error_rate"].as_f64().unwrap();
    assert!((rate - 1.0 / 3.0).abs() < 1e-9, "{rate}");
}

#[tokio::test]
async fn the_provider_that_did_the_work_gets_the_count() {
    let node = Node::start().await;
    assert_eq!(node.store("arweave", b"hello").await, 201);
    // The content id says ipfs, but the caller asked arweave for it.
    let path = "/api/retrieve/ipfs:good?provider=arweave";
    assert_eq!(node.get(path).await, 200);
    let snapshot = node.snapshot().await;
    assert_eq!(counts(&snapshot, "arweave"), [1, 5, 0, 1, 0]);
    assert_eq!(counts(&snapshot, "ipfs"), [0, 0, 0, 0, 0]);
}

#[tokio::test]
async fn wrong_bytes_from_a_provider_are_one_failed_retrieval() {
    let node = Node::start().await;
    // The fake answers "hello", which is not what this hash names.
    assert!(node.get("/api/retrieve/arweave:0x00").await >= 400);
    let snapshot = node.snapshot().await;
    assert_eq!(counts(&snapshot, "arweave"), [0, 0, 0, 0, 1]);
}

#[tokio::test]
async fn a_request_that_never_reached_a_provider_is_not_counted() {
    let node = Node::start().await;
    assert!(node.store_raw("ipfs", "not base64!").await >= 400);
    assert!(node.store("nobody", b"hello").await >= 400);
    assert!(node.get("/api/retrieve/no-colon").await >= 400);
    assert!(node.get("/api/retrieve/nobody:good").await >= 400);
    let snapshot = node.snapshot().await;
    assert_eq!(snapshot["providers"].as_array().unwrap().len(), 2);
    for name in ["ipfs", "arweave"] {
        assert_eq!(counts(&snapshot, name), [0, 0, 0, 0, 0]);
    }
}

#[tokio::test]
async fn cost_is_unknown_not_zero() {
    let node = Node::start().await;
    assert_eq!(node.store("ipfs", b"hello").await, 201);
    let snapshot = node.snapshot().await;
    let p = provider(&snapshot, "ipfs");
    assert_eq!(p.get("cost_to_date"), Some(&Value::Null));
    assert_eq!(snapshot["budget"].get("total_spend"), Some(&Value::Null));
    for tier in snapshot["tiers"].as_array().unwrap() {
        assert_eq!(tier.get("cost_to_date"), Some(&Value::Null));
    }
}
