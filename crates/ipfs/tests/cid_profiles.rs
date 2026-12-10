//! Import-profile and fallback rules for IPFS CIDs (storage-providers#98 review).
//!
//! * A legacy CIDv0 (`Qm...`, stored before the raw-CIDv1 import profile) must still verify after a
//!   cache miss: re-import uses Kubo's legacy defaults for it, the raw-CIDv1 profile otherwise.
//! * Without a reachable Kubo, the provider may only invent a CID that Kubo would assign to the same
//!   bytes: objects up to `RAW_BLOCK_MAX` (one raw block). Larger objects are refused.
//!
//! The Kubo stand-in is a tiny HTTP server on 127.0.0.1 that answers `add?only-hash=true` with a
//! CID that depends only on whether the request carried the raw-CIDv1 import parameters.
use std::io::{BufRead, BufReader, Read, Write};
use std::net::TcpListener;
use std::sync::{Arc, Mutex};

use wrfcoin_ipfs::{IpfsConfig, IpfsStorageProvider};
use wrfcoin_storage_common::hashing::{raw_cid_v1, RAW_BLOCK_MAX};
use wrfcoin_storage_common::{Metadata, StorageProvider};

const LEGACY_CID: &str = "QmLegacyProfileCidForTheSameBytes";
const RAW_PROFILE_CID: &str = "bafybeirawprofilecidforthesamebytes";

/// Starts the stand-in; returns its base URL and the request lines it saw.
fn fake_kubo() -> (String, Arc<Mutex<Vec<String>>>) {
    let listener = TcpListener::bind("127.0.0.1:0").expect("bind");
    let url = format!("http://{}", listener.local_addr().expect("addr"));
    let seen = Arc::new(Mutex::new(Vec::new()));
    let log = Arc::clone(&seen);
    std::thread::spawn(move || {
        for stream in listener.incoming() {
            let Ok(mut stream) = stream else { continue };
            let mut reader = BufReader::new(stream.try_clone().expect("clone"));
            let mut request_line = String::new();
            if reader.read_line(&mut request_line).is_err() {
                continue;
            }
            let (mut length, mut chunked) = (0usize, false);
            loop {
                let mut header = String::new();
                if reader.read_line(&mut header).unwrap_or(0) == 0 || header == "\r\n" {
                    break;
                }
                let lower = header.to_ascii_lowercase();
                if let Some(v) = lower.strip_prefix("content-length:") {
                    length = v.trim().parse().unwrap_or(0);
                }
                if lower.starts_with("transfer-encoding:") && lower.contains("chunked") {
                    chunked = true;
                }
            }
            if chunked {
                loop {
                    let mut size = String::new();
                    reader.read_line(&mut size).ok();
                    let n = usize::from_str_radix(size.trim(), 16).unwrap_or(0);
                    let mut chunk = vec![0u8; n + 2];
                    reader.read_exact(&mut chunk).ok();
                    if n == 0 {
                        break;
                    }
                }
            } else {
                let mut body = vec![0u8; length];
                reader.read_exact(&mut body).ok();
            }
            let hash = if request_line.contains("cid-version=1") {
                RAW_PROFILE_CID
            } else {
                LEGACY_CID
            };
            log.lock()
                .expect("log")
                .push(request_line.trim().to_string());
            let body = format!(r#"{{"Name":"data","Hash":"{hash}","Size":"1"}}"#);
            let _ = write!(
                stream,
                "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                body.len()
            );
        }
    });
    (url, seen)
}

fn metadata(size: usize) -> Metadata {
    Metadata {
        content_type: "application/octet-stream".into(),
        size: size as u64,
        timestamp: 0,
        tags: std::collections::HashMap::new(),
    }
}

#[tokio::test]
async fn legacy_cidv0_reverifies_with_the_legacy_import_profile() {
    let (url, seen) = fake_kubo();
    let provider = IpfsStorageProvider::try_new(IpfsConfig::unauthenticated(url)).expect("client");
    provider
        .verify_retrieved(LEGACY_CID, b"stored before the profile change")
        .await
        .expect("a legacy CIDv0 must verify against Kubo's legacy defaults");
    let lines = seen.lock().expect("log").clone();
    assert!(
        lines.iter().all(|l| !l.contains("cid-version=1")),
        "legacy re-import must not send the raw-CIDv1 parameters: {lines:?}"
    );
}

#[tokio::test]
async fn cidv1_reverifies_with_the_raw_import_profile() {
    let (url, seen) = fake_kubo();
    let provider = IpfsStorageProvider::try_new(IpfsConfig::unauthenticated(url)).expect("client");
    provider
        .verify_retrieved(RAW_PROFILE_CID, b"stored under the raw profile")
        .await
        .expect("a CIDv1 must verify against the raw-CIDv1 import profile");
    let lines = seen.lock().expect("log").clone();
    assert!(
        lines.iter().all(|l| l.contains("cid-version=1")),
        "{lines:?}"
    );
}

#[tokio::test]
async fn unreachable_kubo_fallback_stops_at_the_raw_block_limit() {
    // Port 1 on loopback: connection refused, so `new` (optional Kubo) takes the fallback path.
    let provider =
        IpfsStorageProvider::new(IpfsConfig::unauthenticated("http://127.0.0.1:1".into()));
    let at_limit = vec![7u8; RAW_BLOCK_MAX];
    let id = provider
        .store(&at_limit, &metadata(at_limit.len()))
        .await
        .expect("an object of exactly RAW_BLOCK_MAX bytes is one raw block");
    assert_eq!(id.hash, raw_cid_v1(&at_limit));

    let over = vec![7u8; RAW_BLOCK_MAX + 1];
    assert!(
        provider.store(&over, &metadata(over.len())).await.is_err(),
        "without Kubo, a multi-block object has no CID we can compute: refuse it"
    );
}
