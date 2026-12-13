//! `receipt/v1` verification: the review plugin's two cross-language vectors, and every way a
//! receipt is refused.

mod common;

use common::*;
use rita_gate::receipt::*;
use serde_json::{json, Value};

fn expect<'a>(head: &'a str, diff: &'a str) -> Expect<'a> {
    Expect { repo: REPO, pr: 1, head_sha: head, diff_sha256: diff }
}

/// Re-seal a changed body with the test signer, so that only the check under test can refuse it.
fn resealed(mut receipt: Value, edit: impl FnOnce(&mut Value)) -> Value {
    edit(&mut receipt["body"]);
    let message = canonical(&receipt["body"]).unwrap();
    receipt["digest"] = json!(sha256_hex(message.as_bytes()));
    receipt
}

// ---- the review plugin's vectors ----

const VECTORS: [&str; 2] =
    [include_str!("fixtures/receipt-vector-clean.json"), include_str!("fixtures/receipt-vector-blocking.json")];

fn vector(text: &str) -> (Value, Keyring) {
    let v: Value = serde_json::from_str(text).unwrap();
    let keys = Keyring::default().with(v["public_key"].as_str().unwrap());
    assert!(keys.keys.contains_key(v["key_id"].as_str().unwrap()), "the key id is derived from the key");
    (v, keys)
}

#[test]
fn both_review_plugin_vectors_verify() {
    for (text, verdict) in VECTORS.iter().zip([Verdict::Clean, Verdict::Blocking]) {
        let (v, keys) = vector(text);
        let receipt = &v["receipt"];
        // The canonical form is byte for byte the text the review plugin signed.
        assert_eq!(canonical(&receipt["body"]).unwrap(), v["canonical_body"].as_str().unwrap());
        let subject = &receipt["body"]["subject"];
        let expect = Expect {
            repo: subject["repo"].as_str().unwrap(),
            pr: 7,
            head_sha: subject["head_sha"].as_str().unwrap(),
            diff_sha256: receipt["body"]["diff_sha256"].as_str().unwrap(),
        };
        let ok = verify(receipt, &keys.clone().allowing_fake_engine(), &expect).unwrap();
        assert_eq!(ok.body.verdict, verdict);
        assert_eq!(ok.digest, receipt["digest"].as_str().unwrap());
        assert_eq!(ok.issued_ms, 1_767_323_045_000);
    }
}

/// Seeded red: the vectors were produced by the fake model. Without the test-only setting the
/// gate refuses them, although the signature is good.
#[test]
fn a_fake_engine_receipt_is_refused_unless_a_test_setting_allows_it() {
    for text in VECTORS {
        let (v, keys) = vector(text);
        assert_eq!(authenticate(&v["receipt"], &keys).unwrap_err(), Reject::FakeEngine);
        assert!(authenticate(&v["receipt"], &keys.allowing_fake_engine()).is_ok());
    }
}

/// Seeded red: tampered and stale-head variants of the vectors.
#[test]
fn tampered_and_stale_head_vectors_are_rejected() {
    for text in VECTORS {
        let (v, keys) = vector(text);
        let keys = keys.allowing_fake_engine();
        let good = v["receipt"].clone();
        let subject = good["body"]["subject"].clone();
        let diff = good["body"]["diff_sha256"].as_str().unwrap().to_string();

        // Stale head: the pull request has moved on to another commit.
        let moved = Expect { repo: subject["repo"].as_str().unwrap(), pr: 7, head_sha: HEAD2, diff_sha256: &diff };
        assert!(matches!(verify(&good, &keys, &moved).unwrap_err(), Reject::WrongHead { .. }));

        // The body is edited and the digest left alone.
        let mut t = good.clone();
        t["body"]["subject"]["head_sha"] = json!(HEAD2);
        assert_eq!(verify(&t, &keys, &moved).unwrap_err(), Reject::BadDigest);
        // The body is edited and the digest recomputed: the signature no longer matches.
        let t = resealed(good.clone(), |b| b["subject"]["head_sha"] = json!(HEAD2));
        assert_eq!(verify(&t, &keys, &moved).unwrap_err(), Reject::BadSignature);
        let t = resealed(good.clone(), |b| b["reviewer"]["engine"] = json!("child"));
        assert_eq!(authenticate(&t, &keys).unwrap_err(), Reject::BadSignature);
        let t = resealed(good.clone(), |b| b["issued_at"] = json!("2027-01-01T00:00:00Z"));
        assert_eq!(authenticate(&t, &keys).unwrap_err(), Reject::BadSignature);
        // One bit of the signature.
        let mut t = good.clone();
        let mut sig = base64_decode(t["signature"]["value"].as_str().unwrap()).unwrap();
        sig[5] ^= 1;
        t["signature"]["value"] = json!(base64_encode(&sig));
        assert_eq!(authenticate(&t, &keys).unwrap_err(), Reject::BadSignature);
    }
    // The blocking vector rewritten as clean.
    let (v, keys) = vector(VECTORS[1]);
    let t = resealed(v["receipt"].clone(), |b| {
        b["verdict"] = json!("clean");
        b["findings"]["counts"]["blocking"] = json!(0);
    });
    assert_eq!(authenticate(&t, &keys.allowing_fake_engine()).unwrap_err(), Reject::BadSignature);
}

// ---- trust ----

/// Seeded red: the key a receipt carries is never trusted. A stranger signs a well-formed
/// receipt with their own key and embeds that key; it verifies against itself and against
/// nothing the gate holds.
#[test]
fn the_embedded_public_key_is_never_trusted() {
    let stranger = Signer::from_seed([9; 32]);
    // Under the stranger's own key id: not in the trust store.
    let own = stranger.seal(&clean(HEAD)).unwrap();
    assert!(matches!(authenticate(&own, &keys()).unwrap_err(), Reject::UntrustedKey(_)));
    assert!(matches!(authenticate(&own, &Keyring::default()).unwrap_err(), Reject::UntrustedKey(_)));
    assert!(
        authenticate(&own, &Keyring::default().with(&stranger.public_key())).is_ok(),
        "it is well formed; only trust is missing"
    );

    // Claiming the trusted key id, signed by the stranger, with the stranger's key embedded:
    // the embedded key would verify it, the trusted key does not.
    let mut forged = resealed(own.clone(), |b| b["key_id"] = json!(signer().key_id()));
    forged["signature"]["key_id"] = json!(signer().key_id());
    let body = canonical(&forged["body"]).unwrap();
    let pair = ed25519_compact::KeyPair::from_seed(ed25519_compact::Seed::new([9; 32]));
    forged["signature"]["value"] = json!(base64_encode(pair.sk.sign(body.as_bytes(), None).as_ref()));
    assert_eq!(forged["signature"]["public_key"], json!(stranger.public_key()));
    assert!(pair
        .pk
        .verify(
            body.as_bytes(),
            &ed25519_compact::Signature::from_slice(
                &base64_decode(forged["signature"]["value"].as_str().unwrap()).unwrap()
            )
            .unwrap()
        )
        .is_ok());
    assert_eq!(authenticate(&forged, &keys()).unwrap_err(), Reject::BadSignature);

    // A trust store that files the stranger's key under the trusted id is caught: the id is derived from the key.
    let mut wrong = Keyring::default();
    wrong.keys.insert(signer().key_id(), stranger.public_key());
    assert!(matches!(authenticate(&seal(&clean(HEAD)), &wrong).unwrap_err(), Reject::UntrustedKey(_)));
    // Removing the embedded key changes nothing for a good receipt: it is not read.
    let mut bare = seal(&clean(HEAD));
    bare["signature"]["public_key"] = json!("not even base64");
    assert!(authenticate(&bare, &keys()).is_ok());
}

// ---- subject ----

#[test]
fn a_sealed_receipt_verifies_for_its_head_and_diff() {
    let receipt = seal(&clean(HEAD));
    let diff = diff_sha();
    let v = verify(&receipt, &keys(), &expect(HEAD, &diff)).unwrap();
    assert_eq!(v.head(), HEAD);
    assert_eq!(v.digest, sha256_hex(canonical(&receipt["body"]).unwrap().as_bytes()));
    let again: Value = serde_json::from_str(&receipt.to_string()).unwrap();
    assert_eq!(verify(&again, &keys(), &expect(HEAD, &diff)).unwrap().digest, v.digest);
}

/// Seeded red: an authentic receipt for another head commit, another diff, another pull
/// request, or no pull request at all.
#[test]
fn a_receipt_for_a_different_head_diff_or_pull_request_is_rejected() {
    let receipt = seal(&clean(HEAD));
    let diff = diff_sha();
    let err = verify(&receipt, &keys(), &expect(HEAD2, &diff)).unwrap_err();
    assert_eq!(err, Reject::WrongHead { receipt: HEAD.to_string(), expected: HEAD2.to_string() });
    assert!(err.to_string().contains("another head"));
    let other = sha256_hex(b"the diff changed");
    assert!(matches!(verify(&receipt, &keys(), &expect(HEAD, &other)).unwrap_err(), Reject::WrongDiff { .. }));
    let elsewhere = Expect { repo: "acme/other", pr: 1, head_sha: HEAD, diff_sha256: &diff };
    assert!(matches!(verify(&receipt, &keys(), &elsewhere).unwrap_err(), Reject::WrongSubject(_)));
    let other_pr = Expect { repo: REPO, pr: 2, head_sha: HEAD, diff_sha256: &diff };
    assert!(matches!(verify(&receipt, &keys(), &other_pr).unwrap_err(), Reject::WrongSubject(_)));
    let mut no_pr = clean(HEAD);
    no_pr.subject.pr = None;
    assert!(matches!(verify(&seal(&no_pr), &keys(), &expect(HEAD, &diff)).unwrap_err(), Reject::WrongSubject(_)));
}

// ---- shape ----

/// Seeded red: things that are not review verdicts, each signed by the trusted key so that only
/// the shape check can refuse them.
#[test]
fn malformed_receipts_are_rejected_even_when_signed_by_a_trusted_key() {
    let sealed = |edit: fn(&mut Body)| {
        let mut b = clean(HEAD);
        edit(&mut b);
        authenticate(&seal(&b), &keys()).unwrap_err()
    };
    assert!(
        matches!(sealed(|b| b.findings.counts.insert("blocking".into(), 2).map_or((), |_| ())), Reject::Malformed(_)),
        "clean with blocking findings"
    );
    assert!(matches!(sealed(|b| b.verdict = Verdict::Blocking), Reject::Malformed(_)), "blocking with a zero count");
    assert!(matches!(sealed(|b| b.subject.head_sha = "main".into()), Reject::Malformed(_)));
    assert!(matches!(sealed(|b| b.lenses.clear()), Reject::Malformed(_)));
    assert!(matches!(sealed(|b| b.issued_at = "2026-12-12T00:00:00+02:00".into()), Reject::Malformed(_)));
    assert!(matches!(sealed(|b| b.kind = "grant_approved".into()), Reject::WrongKind(_)));
    assert!(matches!(sealed(|b| b.schema = "receipt/v2".into()), Reject::WrongKind(_)));
    assert_eq!(sealed(|b| b.reviewer.engine = "fake".into()), Reject::FakeEngine);

    // Values the body type cannot hold, signed by hand.
    let hand = |edit: fn(&mut Value)| {
        let mut r = resealed(seal(&clean(HEAD)), edit);
        let message = canonical(&r["body"]).unwrap_or_default();
        let pair = ed25519_compact::KeyPair::from_seed(ed25519_compact::Seed::new([7; 32]));
        r["signature"]["value"] = json!(base64_encode(pair.sk.sign(message.as_bytes(), None).as_ref()));
        authenticate(&r, &keys()).unwrap_err()
    };
    assert!(matches!(hand(|b| b["verdict"] = json!("incomplete")), Reject::Malformed(_)));
    assert!(matches!(hand(|b| b["verdict"] = json!("pass")), Reject::Malformed(_)));
    assert!(matches!(hand(|b| b["note"] = json!("x")), Reject::Malformed(_)), "unknown body field");

    let mut float = seal(&clean(HEAD));
    float["body"]["findings"]["counts"]["advisory"] = json!(1.5);
    assert!(matches!(authenticate(&float, &keys()).unwrap_err(), Reject::Malformed(_)), "floats are refused");

    // The envelope.
    let mut extra = seal(&clean(HEAD));
    extra["note"] = json!("x");
    assert!(matches!(authenticate(&extra, &keys()).unwrap_err(), Reject::Malformed(_)));
    let mut alg = seal(&clean(HEAD));
    alg["signature"]["alg"] = json!("none");
    assert!(matches!(authenticate(&alg, &keys()).unwrap_err(), Reject::Malformed(_)));
    let mut mismatch = seal(&clean(HEAD));
    mismatch["signature"]["key_id"] = json!("ed25519:0000000000000000");
    assert!(matches!(authenticate(&mismatch, &keys()).unwrap_err(), Reject::Malformed(_)));
    assert!(matches!(authenticate(&json!("not an object"), &keys()).unwrap_err(), Reject::Malformed(_)));
    assert!(matches!(
        authenticate(&json!({"body": {}, "digest": "", "signature": {}}), &keys()).unwrap_err(),
        Reject::BadDigest
    ));
}

#[test]
fn canonical_json_and_base64_follow_the_format() {
    let v = json!({"b": [1, {"z": null, "a": "é\n\"q\"\u{1}\u{7f}/"}], "a": true, "n": -3});
    assert_eq!(
        canonical(&v).unwrap(),
        "{\"a\":true,\"b\":[1,{\"a\":\"é\\n\\\"q\\\"\\u0001\u{7f}/\",\"z\":null}],\"n\":-3}"
    );
    assert!(canonical(&json!({"cost": 0.5})).is_err());
    for bytes in [&b""[..], b"f", b"fo", b"foo", b"foob", &[0xff, 0xfe, 0xfd, 0xfc]] {
        assert_eq!(base64_decode(&base64_encode(bytes)).unwrap(), bytes);
    }
    assert_eq!(base64_encode(b"fo"), "Zm8=");
    // Seeded red: loose base64 is refused.
    for bad in ["Zm8", "Zm8=\n", "Zm9=", "Z=8=", "Zm 8", "Zm8-"] {
        assert!(base64_decode(bad).is_none(), "{bad:?}");
    }
    assert_eq!(rfc3339(1_767_323_045_000), "2026-01-02T03:04:05Z");
    assert_eq!(rfc3339(0), "1970-01-01T00:00:00Z");
}

/// What the test signer seals has the fields the review plugin's schema requires and no others.
#[test]
fn sealed_receipts_fit_the_review_plugins_schema() {
    let schema: Value = serde_json::from_str(include_str!("../../schema/receipt.v1.schema.json")).unwrap();
    let mut body = blocking(HEAD, &["f1"]);
    body.parent = Some(sha256_hex(b"p"));
    let receipt = seal(&body);
    let check = |schema: &Value, value: &Value, what: &str| {
        let props = schema["properties"].as_object().unwrap();
        for key in value.as_object().unwrap().keys() {
            assert!(props.contains_key(key), "{what}: {key} is not in the schema");
        }
        for required in schema["required"].as_array().unwrap() {
            assert!(value.get(required.as_str().unwrap()).is_some(), "{what}: {required} is required");
        }
    };
    check(&schema, &receipt, "envelope");
    let body_schema = &schema["properties"]["body"];
    check(body_schema, &receipt["body"], "body");
    check(&schema["properties"]["signature"], &receipt["signature"], "signature");
    check(&body_schema["properties"]["subject"], &receipt["body"]["subject"], "subject");
    check(&body_schema["properties"]["findings"], &receipt["body"]["findings"], "findings");
    check(
        &body_schema["properties"]["findings"]["properties"]["items"]["items"],
        &receipt["body"]["findings"]["items"][0],
        "item",
    );
    check(&body_schema["properties"]["reviewer"], &receipt["body"]["reviewer"], "reviewer");
    assert_eq!(body_schema["properties"]["kind"]["const"], KIND);
    assert_eq!(body_schema["properties"]["schema"]["const"], SCHEMA);
}
