from polymarket._internal.environment import PRODUCTION_CONFIG
from polymarket._internal.wallet import (
    classify_account,
    classify_wallet_type,
    derive_beacon_deposit_wallet_address,
    derive_proxy_wallet_address,
    derive_safe_wallet_address,
    derive_uups_deposit_wallet_address,
    signature_type_for,
)

SIGNER = "0x0000000000000000000000000000000000000001"

EXPECTED_UUPS_DEPOSIT = "0x57ffbc34de23124faeb8387fcd689d314e57accd"
EXPECTED_BEACON_DEPOSIT = "0x94bf330955a0b957662feaf878de77bf25f76cd9"
EXPECTED_PROXY = "0x7754536ecd85c00b2e0cf9c1aa679340d8550756"
EXPECTED_SAFE = "0x766b6851a199bf91ae3fa13b1cfac5187355118f"


def test_derive_uups_deposit_wallet_address_matches_ts_golden_vector() -> None:
    derived = derive_uups_deposit_wallet_address(SIGNER, PRODUCTION_CONFIG.wallet_derivation)
    assert derived.lower() == EXPECTED_UUPS_DEPOSIT


def test_derive_beacon_deposit_wallet_address_matches_ts_golden_vector() -> None:
    derived = derive_beacon_deposit_wallet_address(SIGNER, PRODUCTION_CONFIG.wallet_derivation)
    assert derived.lower() == EXPECTED_BEACON_DEPOSIT


def test_derive_proxy_wallet_address_matches_ts_golden_vector() -> None:
    derived = derive_proxy_wallet_address(SIGNER, PRODUCTION_CONFIG.wallet_derivation)
    assert derived.lower() == EXPECTED_PROXY


def test_derive_safe_wallet_address_matches_ts_golden_vector() -> None:
    derived = derive_safe_wallet_address(SIGNER, PRODUCTION_CONFIG.wallet_derivation)
    assert derived.lower() == EXPECTED_SAFE


def test_signature_type_for_each_wallet_type() -> None:
    assert signature_type_for("EOA") == 0
    assert signature_type_for("POLY_PROXY") == 1
    assert signature_type_for("GNOSIS_SAFE") == 2
    assert signature_type_for("DEPOSIT_WALLET") == 3


def test_classify_wallet_type_returns_eoa_when_wallet_equals_signer() -> None:
    result = classify_wallet_type(
        signer=SIGNER, wallet=SIGNER, config=PRODUCTION_CONFIG.wallet_derivation
    )
    assert result == "EOA"


def test_classify_wallet_type_returns_deposit_wallet_for_uups_address() -> None:
    result = classify_wallet_type(
        signer=SIGNER,
        wallet=EXPECTED_UUPS_DEPOSIT,
        config=PRODUCTION_CONFIG.wallet_derivation,
    )
    assert result == "DEPOSIT_WALLET"


def test_classify_wallet_type_returns_deposit_wallet_for_beacon_address() -> None:
    result = classify_wallet_type(
        signer=SIGNER,
        wallet=EXPECTED_BEACON_DEPOSIT,
        config=PRODUCTION_CONFIG.wallet_derivation,
    )
    assert result == "DEPOSIT_WALLET"


def test_classify_wallet_type_returns_poly_proxy_for_derived_address() -> None:
    result = classify_wallet_type(
        signer=SIGNER,
        wallet=EXPECTED_PROXY,
        config=PRODUCTION_CONFIG.wallet_derivation,
    )
    assert result == "POLY_PROXY"


def test_classify_wallet_type_returns_gnosis_safe_for_derived_address() -> None:
    result = classify_wallet_type(
        signer=SIGNER,
        wallet=EXPECTED_SAFE,
        config=PRODUCTION_CONFIG.wallet_derivation,
    )
    assert result == "GNOSIS_SAFE"


def test_classify_wallet_type_is_case_insensitive() -> None:
    upper = EXPECTED_UUPS_DEPOSIT.upper().replace("0X", "0x")
    result = classify_wallet_type(
        signer=SIGNER, wallet=upper, config=PRODUCTION_CONFIG.wallet_derivation
    )
    assert result == "DEPOSIT_WALLET"


def test_classify_account_treats_unrelated_wallet_as_session_key_wallet() -> None:
    result = classify_account(
        signer=SIGNER,
        wallet="0x0000000000000000000000000000000000000002",
        config=PRODUCTION_CONFIG.wallet_derivation,
    )

    assert result.wallet_type == "DEPOSIT_WALLET"
    assert result.signer_type == "SESSION_KEY"


def test_classify_account_prefers_the_wallet_type_the_server_states() -> None:
    config = PRODUCTION_CONFIG.wallet_derivation
    foreign = "0x0000000000000000000000000000000000000002"

    stated_proxy = classify_account(
        signer=SIGNER, wallet=EXPECTED_SAFE, config=config, stated_wallet_type="POLY_PROXY"
    )
    assert (stated_proxy.signer_type, stated_proxy.wallet_type) == ("OWNER", "POLY_PROXY")
    # A Safe the signer does not derive is still the signer's own.
    foreign_safe = classify_account(
        signer=SIGNER, wallet=foreign, config=config, stated_wallet_type="GNOSIS_SAFE"
    )
    assert (foreign_safe.signer_type, foreign_safe.wallet_type) == ("OWNER", "GNOSIS_SAFE")
    # A Deposit Wallet the signer does not derive is held through a session key.
    foreign_deposit = classify_account(
        signer=SIGNER, wallet=foreign, config=config, stated_wallet_type="DEPOSIT_WALLET"
    )
    assert (foreign_deposit.signer_type, foreign_deposit.wallet_type) == (
        "SESSION_KEY",
        "DEPOSIT_WALLET",
    )
