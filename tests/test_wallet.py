"""vons/wallet.py with fake HTTP and a fake card. No network, no real card data."""
import pytest

from vons import wallet

FAKE_PAN = "378282246310005"  # American Express's published test number
FAKE_CVV = "1234"


class V:
    gid, store, zip, token = "300-x", 2345, "90210", "t"
    user = {"UUID": "u-1"}


class Resp:
    def __init__(self, data, status=200):
        self.data, self.status_code, self.headers, self.text = data, status, {"content-type": "application/json"}, ""

    def json(self):
        return self.data


def card():
    return {"pan": FAKE_PAN, "cvv": FAKE_CVV, "expiry": "09/31", "name": "JANE DOE", "zip": "90210",
            "network": "american express"}


def test_brand():
    assert wallet.brand(FAKE_PAN, "american express") == "amex"
    assert wallet.brand("4111111111111111") == "visa"
    assert wallet.brand("371449635398431") == "amex"


def test_load_card(tmp_path):
    f = tmp_path / "c.yaml"
    f.write_text("number: '3782 8224 6310 005'\nexpiry: 09/31\ncvv: '1234'\nname_on_card: JANE DOE\nbilling_zip: '90210'\nnetwork: American Express\n")
    c = wallet.load_card(f)
    assert c["pan"] == FAKE_PAN and c["expiry"] == "09/31" and c["zip"] == "90210"


def test_tokenize_body_shape_and_no_plain_card():
    body = wallet.tokenize_body(V, card(), ["ENCPAN", "ENCCVV", "INTEG"])
    assert body["paymentInstrument"]["card"] == {"cardBrand": "amex", "ccAccountNum": "ENCPAN", "ccExp": "09/31"}
    assert body["cardholderVerification"] == {"ccCardVerifyNum": "ENCCVV"}
    assert body["pageEncryption"]["pieIntegrityCheck"] == "INTEG" and body["saveCardFlag"] == "true"
    assert body["cardHolderName"] == "Jane Doe" and body["uid"] == "u-1" and body["customerId"] == "300-x"
    dump = repr(body)
    assert FAKE_PAN not in dump and FAKE_CVV not in dump


def test_add_posts_to_tokenize_and_hides_errors(monkeypatch):
    monkeypatch.setattr(wallet, "pie_encrypt", lambda pan, cvv, fetch=None: ["E", "C", "I"])
    sent = []
    w = wallet.Wallet(V, send=lambda m, u, json=None, headers=None: sent.append((m, u, json, headers)) or Resp({"masked": "0005"}))
    assert w.add(card()) == {"masked": "0005"}
    m, u, body, h = sent[0]
    assert (m, u) == ("POST", wallet.TOKENIZE_CARD) and h["issuer"] == "chase" and h["gid"] == "300-x"
    bad = wallet.Wallet(V, send=lambda *a, **k: Resp({"message": "nope"}, 412))
    with pytest.raises(wallet.CheckoutError) as e:
        bad.add(card())
    assert FAKE_PAN not in str(e.value) and FAKE_CVV not in str(e.value)


def test_list_parses_methods():
    w = wallet.Wallet(V, send=lambda *a, **k: Resp({"paymentMethods": [{"maskedNumber": "0005", "defaultAccount": True}]}))
    assert w.list()[0]["maskedNumber"] == "0005"


def test_pie_encrypt_runs_node_with_fake_scripts():
    # A stand-in for Chase's scripts: proves the node bridge passes pan/cvv in and parses the result.
    fake = "function ValidatePANChecksum(p){return true}\nfunction ProtectPANandCVV(p,c,k){return ['E'+p.slice(-4),'C'+c.length,'I']}"
    assert wallet.pie_encrypt(FAKE_PAN, FAKE_CVV, fetch=lambda u: fake if "encryption" in u else "") == ["E0005", "C4", "I"]
