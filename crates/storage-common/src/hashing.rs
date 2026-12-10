use sha2::{Digest, Sha256};

use crate::types::{ContentId, EnvironmentalReport};

/// Compute a SHA-256 digest and return raw bytes.
pub fn sha256_digest(data: &[u8]) -> [u8; 32] {
    let mut hasher = Sha256::new();
    hasher.update(data);
    let result = hasher.finalize();
    let mut out = [0u8; 32];
    out.copy_from_slice(&result);
    out
}

/// Largest object stored as a single raw IPFS block (Kubo chunk size and bitswap block limit).
/// Up to this size, the CID Kubo assigns under the client's import parameters equals [`raw_cid_v1`].
pub const RAW_BLOCK_MAX: usize = 1 << 20;

/// CIDv1 of `data` as one raw block: multibase `b` (base32, lowercase, no padding) over
/// `0x01` (CIDv1) `0x55` (raw codec) `0x12 0x20` (sha2-256, 32 bytes) + SHA-256(data).
///
/// The CID is just the SHA-256 of the bytes, so anyone holding them can verify it offline. It is the
/// CID Kubo returns for `add?cid-version=1&raw-leaves=true&chunker=size-1048576` when
/// `data.len() <= RAW_BLOCK_MAX` (`bafkrei...`).
pub fn raw_cid_v1(data: &[u8]) -> String {
    let digest = sha256_digest(data);
    let mut binary = Vec::with_capacity(36);
    binary.extend_from_slice(&[0x01, 0x55, 0x12, 0x20]);
    binary.extend_from_slice(&digest);
    format!("b{}", base32_lower(&binary))
}

/// RFC 4648 base32, lowercase alphabet, no padding (the multibase `b` encoding).
fn base32_lower(bytes: &[u8]) -> String {
    const ALPHABET: &[u8; 32] = b"abcdefghijklmnopqrstuvwxyz234567";
    let mut out = String::with_capacity(bytes.len().div_ceil(5) * 8);
    let (mut buffer, mut bits) = (0u32, 0u32);
    for &byte in bytes {
        buffer = (buffer << 8) | u32::from(byte);
        bits += 8;
        while bits >= 5 {
            bits -= 5;
            out.push(ALPHABET[((buffer >> bits) & 31) as usize] as char);
        }
    }
    if bits > 0 {
        out.push(ALPHABET[((buffer << (5 - bits)) & 31) as usize] as char);
    }
    out
}

/// IPFS content ID of `data`: a CIDv1 raw block ([`raw_cid_v1`]).
///
/// This is a real CID: for `data.len() <= RAW_BLOCK_MAX` it equals what Kubo returns for the same
/// bytes under the client's import parameters, and any gateway can serve it. (It used to be a
/// `Qm` + base58 multihash of the raw bytes, which no IPFS node ever assigns to those bytes.)
pub fn ipfs_content_id(data: &[u8]) -> ContentId {
    ContentId {
        provider: "ipfs".to_string(),
        hash: raw_cid_v1(data),
    }
}

/// Generate a Filecoin-style content ID.
///
/// Format: `bafy` + base58(SHA-256(data))
pub fn filecoin_content_id(data: &[u8]) -> ContentId {
    let digest = sha256_digest(data);
    ContentId {
        provider: "filecoin".to_string(),
        hash: format!("bafy{}", bs58::encode(digest).into_string()),
    }
}

/// Compute a content-addressed identifier from a canonical `EnvironmentalReport`.
///
/// The CID is derived from the deterministic `serde_json` serialization of the
/// report, making it verifiable by any consumer (mobile, backend, smart contracts)
/// that holds the same report. The hash format is an IPFS CIDv1 raw block (see [`raw_cid_v1`]).
///
/// # Errors
///
/// Returns `Err` if `serde_json::to_vec` fails (which should not happen for
/// well-formed reports).
///
/// # Alignment with core4 / backend
///
/// Using `serde_json` serialization as the canonical wire format mirrors the approach
/// used in `core4/native-chain` state-root computation and the backend's weather
/// ingestion pipeline. Any party with the report JSON can independently verify the CID.
pub fn observation_content_id(report: &EnvironmentalReport) -> Result<ContentId, String> {
    let bytes = serde_json::to_vec(report)
        .map_err(|e| format!("observation_content_id: serialization failed: {e}"))?;
    Ok(ipfs_content_id(&bytes))
}

/// Generate an Arweave-style content ID.
///
/// Format: base64url(SHA-256(data)) with no padding.
pub fn arweave_content_id(data: &[u8]) -> ContentId {
    use base64::engine::general_purpose::URL_SAFE_NO_PAD;
    use base64::Engine;

    let digest = sha256_digest(data);
    ContentId {
        provider: "arweave".to_string(),
        hash: URL_SAFE_NO_PAD.encode(digest),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_sha256_deterministic() {
        let a = sha256_digest(b"hello weather data");
        let b = sha256_digest(b"hello weather data");
        assert_eq!(a, b);
    }

    #[test]
    fn test_sha256_different_data() {
        let a = sha256_digest(b"data A");
        let b = sha256_digest(b"data B");
        assert_ne!(a, b);
    }

    #[test]
    fn test_ipfs_content_id_prefix() {
        let cid = ipfs_content_id(b"test");
        assert_eq!(cid.provider, "ipfs");
        assert!(cid.hash.starts_with("bafkrei"), "got: {}", cid.hash);
    }

    /// Known answers taken from Kubo v0.24.0 (`ipfs add --cid-version=1 --raw-leaves
    /// --chunker=size-1048576`) for these exact bytes.
    #[test]
    fn test_raw_cid_v1_matches_kubo_known_answers() {
        assert_eq!(
            raw_cid_v1(b""),
            "bafkreihdwdcefgh4dqkjv67uzcmw7ojee6xedzdetojuzjevtenxquvyku"
        );
        assert_eq!(
            raw_cid_v1(b"hello"),
            "bafkreibm6jg3ux5qumhcn2b3flc3tyu6dmlb4xa7u5bf44yegnrjhc4yeq"
        );
        assert_eq!(ipfs_content_id(b"hello").hash, raw_cid_v1(b"hello"));
    }

    #[test]
    fn test_raw_cid_v1_shape() {
        let cid = raw_cid_v1(b"test");
        // 'b' + base32(36 bytes) without padding = 1 + 58 characters.
        assert_eq!(cid.len(), 59, "got: {cid}");
        assert!(cid[1..]
            .bytes()
            .all(|c| c.is_ascii_lowercase() || (b'2'..=b'7').contains(&c)));
    }

    #[test]
    fn test_filecoin_content_id_prefix() {
        let cid = filecoin_content_id(b"test");
        assert_eq!(cid.provider, "filecoin");
        assert!(cid.hash.starts_with("bafy"), "got: {}", cid.hash);
    }

    #[test]
    fn test_arweave_content_id_format() {
        let cid = arweave_content_id(b"test");
        assert_eq!(cid.provider, "arweave");
        // base64url of a 32-byte digest is 43 chars (no padding)
        assert_eq!(cid.hash.len(), 43);
    }

    #[test]
    fn test_ipfs_content_id_deterministic() {
        let a = ipfs_content_id(b"same data");
        let b = ipfs_content_id(b"same data");
        assert_eq!(a, b);
    }

    // ---- observation_content_id tests ----

    fn sample_report() -> crate::types::EnvironmentalReport {
        use crate::types::{EnvironmentalDomain, GeoLocation, ReportPayload, WeatherPayload};
        crate::types::EnvironmentalReport {
            report_id: "hash-test-001".to_string(),
            domain: EnvironmentalDomain::Weather,
            station_id: "stn-hash-1".to_string(),
            location: GeoLocation {
                latitude: 40.0,
                longitude: -105.0,
                altitude_m: None,
            },
            observed_at: 1_000_000,
            submitted_at: 1_000_001,
            payload: ReportPayload::Weather(WeatherPayload {
                temperature_c: Some(20.0),
                humidity_percent: Some(60.0),
                pressure_hpa: Some(1013.0),
                ..Default::default()
            }),
            quality_score: Some(0.92),
            provenance: None,
        }
    }

    #[test]
    fn test_observation_content_id_is_ipfs_prefixed() {
        let cid = observation_content_id(&sample_report()).unwrap();
        assert_eq!(cid.provider, "ipfs");
        assert!(cid.hash.starts_with("bafkrei"), "got: {}", cid.hash);
    }

    #[test]
    fn test_observation_content_id_is_deterministic() {
        let report = sample_report();
        let a = observation_content_id(&report).unwrap();
        let b = observation_content_id(&report).unwrap();
        assert_eq!(a, b, "same report must always produce the same CID");
    }

    #[test]
    fn test_observation_content_id_differs_for_different_reports() {
        let report_a = sample_report();
        let mut report_b = sample_report();
        report_b.report_id = "hash-test-002".to_string();
        let cid_a = observation_content_id(&report_a).unwrap();
        let cid_b = observation_content_id(&report_b).unwrap();
        assert_ne!(
            cid_a, cid_b,
            "different reports must produce different CIDs"
        );
    }

    #[test]
    fn test_observation_content_id_changes_when_payload_changes() {
        use crate::types::ReportPayload;
        let report_a = sample_report();
        let mut report_b = sample_report();
        if let ReportPayload::Weather(ref mut w) = report_b.payload {
            w.temperature_c = Some(99.9);
        }
        let cid_a = observation_content_id(&report_a).unwrap();
        let cid_b = observation_content_id(&report_b).unwrap();
        assert_ne!(cid_a, cid_b, "payload change must change the CID");
    }
}
