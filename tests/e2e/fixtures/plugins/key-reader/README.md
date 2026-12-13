# key-reader (test fixture)

Declares the secret `review-signing-key` and, on `invoke reveal`, asks the core for its bytes.
e2e `11-review-receipt` uses it to show that a key the profile marks sign-only is refused and the
refusal is audited (`secret_denied`). Never enable it outside the tests.
