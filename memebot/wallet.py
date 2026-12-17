from __future__ import annotations

import base64
import json

import base58
from solders.keypair import Keypair
from solders.message import to_bytes_versioned
from solders.transaction import VersionedTransaction


def load_keypair(secret: str) -> Keypair:
    """Accepts a base58 private key (Phantom/Solflare export) or a JSON byte array (solana-keygen)."""
    secret = secret.strip()
    if secret.startswith("["):
        return Keypair.from_bytes(bytes(json.loads(secret)))
    raw = base58.b58decode(secret)
    if len(raw) == 64:
        return Keypair.from_bytes(raw)
    if len(raw) == 32:
        return Keypair.from_seed(raw)
    raise ValueError("Unrecognised private key format")


def sign_transaction_b64(tx_b64: str, keypair: Keypair) -> str:
    """Add our signature to a Jupiter-built transaction, keeping any signatures already on it
    (Ultra can include a second, gasless-payer signer)."""
    tx = VersionedTransaction.from_bytes(base64.b64decode(tx_b64))
    msg = tx.message
    n_signers = msg.header.num_required_signatures
    signers = list(msg.account_keys[:n_signers])
    if keypair.pubkey() not in signers:
        raise ValueError("Transaction does not require this wallet's signature")
    sigs = list(tx.signatures)
    sigs[signers.index(keypair.pubkey())] = keypair.sign_message(to_bytes_versioned(msg))
    signed = VersionedTransaction.populate(msg, sigs)
    return base64.b64encode(bytes(signed)).decode()
