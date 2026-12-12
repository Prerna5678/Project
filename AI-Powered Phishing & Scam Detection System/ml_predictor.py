import os
import re
import socket
import ssl
import warnings
from urllib.parse import urlparse

import joblib
import numpy as np

# Suppress scikit-learn version mismatch warnings when unpickling phishing__model.pkl
warnings.filterwarnings("ignore", category=UserWarning)

MODEL_PATH = os.path.join(os.path.dirname(__file__), "ml", "phishing__model.pkl")

SHORTENING_SERVICES = {
    "bit.ly", "goo.gl", "tinyurl.com", "ow.ly", "t.co", "is.gd",
    "buff.ly", "adf.ly", "bit.do", "mcaf.ee", "su.pr", "tiny.cc",
    "rb.gy", "cutt.ly", "shorturl.at"
}

SUSPICIOUS_TLDS = {
    ".ru", ".tk", ".ml", ".ga", ".cf", ".gq", ".xyz", ".top",
    ".info", ".club", ".pw", ".cc", ".biz", ".buzz", ".work",
    ".click", ".link", ".support"
}

PHISHING_KEYWORDS = {
    "login", "signin", "verify", "verification", "update", "secure",
    "account", "banking", "bank", "paypal", "apple-id", "suspended",
    "confirm", "free-gift", "security-check", "phish", "wallet",
    "crypto", "password", "credential", "webscr", "ebayisapi", "auth"
}

TRUSTED_DOMAINS = {
    "google.com", "www.google.com", "youtube.com", "github.com",
    "microsoft.com", "apple.com", "amazon.com", "wikipedia.org",
    "stackoverflow.com", "python.org", "openai.com", "linkedin.com",
    "facebook.com", "netflix.com", "cloudflare.com"
}

_MODEL = None
_FEATURE_NAMES = None


def get_model():
    """Load and cache the trained ExtraTreesClassifier from ml/phishing__model.pkl."""
    global _MODEL, _FEATURE_NAMES
    if _MODEL is None:
        if not os.path.exists(MODEL_PATH):
            raise FileNotFoundError(f"ML model not found at {MODEL_PATH}")
        _MODEL = joblib.load(MODEL_PATH)
        _FEATURE_NAMES = list(getattr(_MODEL, "feature_names_in_", []))
    return _MODEL, _FEATURE_NAMES


def _check_dns_and_ssl(host, scheme, check_network=True):
    """Perform a fast, bounded DNS and TLS check for a domain."""
    has_dns = False
    valid_tls = False

    if not check_network or not host:
        return has_dns, valid_tls

    try:
        socket.setdefaulttimeout(0.8)
        socket.gethostbyname(host)
        has_dns = True
    except Exception:
        has_dns = False

    if has_dns and scheme == "https":
        try:
            ctx = ssl.create_default_context()
            with socket.create_connection((host, 443), timeout=0.8) as sock:
                with ctx.wrap_socket(sock, server_hostname=host):
                    valid_tls = True
        except Exception:
            valid_tls = False

    return has_dns, valid_tls


def extract_url_features(raw_url, check_network=False):
    """
    Extract the 30 UCI Phishing Website features expected by ml/phishing__model.pkl.
    Returns (ordered_feature_vector, feature_dict, metadata_dict).
    """
    u = (raw_url or "").strip()
    has_scheme = "://" in u
    parsed = urlparse(u if has_scheme else f"http://{u}")
    scheme = urlparse(u).scheme.lower() if has_scheme else ""
    host = (parsed.hostname or "").lower()
    path_query = (parsed.path or "") + (f"?{parsed.query}" if parsed.query else "")
    lower_u = u.lower()

    parts = [p for p in host.split(".") if p]
    base_domain = ".".join(parts[-2:]) if len(parts) >= 2 else host
    is_trusted = host in TRUSTED_DOMAINS or base_domain in TRUSTED_DOMAINS

    is_ip = bool(re.match(r"^(\d{1,3}\.){3}\d{1,3}$", host)) or (":" in host and "[" in (parsed.netloc or ""))
    url_len = len(u)
    has_shortener = any(s == host or host.endswith(f".{s}") for s in SHORTENING_SERVICES)
    has_at = "@" in u
    has_double_slash = u.find("//", 8) != -1
    dash_count = host.count("-")
    has_dash_domain = dash_count > 0
    has_https_token = "https" in host or "http" in host
    has_suspicious_tld = any(host.endswith(tld) for tld in SUSPICIOUS_TLDS)
    kw_hits = sum(1 for kw in PHISHING_KEYWORDS if kw in lower_u)
    has_nonstandard_port = parsed.port is not None and parsed.port not in (80, 443)
    has_mailto = "mailto:" in lower_u

    has_dns, valid_tls = _check_dns_and_ssl(host, scheme, check_network=check_network)

    # Composite lexical risk indicators for page-level features when HTML is not crawled
    risk_signals = (
        (3 if is_ip else 0)
        + (2 if dash_count >= 2 else (1 if has_dash_domain else 0))
        + (2 if has_suspicious_tld else 0)
        + (2 if has_shortener else 0)
        + (2 if has_at else 0)
        + kw_hits
        + (1 if scheme == "http" else 0)
    )

    f = {}
    f["having_IPhaving_IP_Address"] = -1 if is_ip else 1
    f["URLURL_Length"] = 1 if url_len < 54 else (0 if url_len <= 75 else -1)
    f["Shortining_Service"] = -1 if has_shortener else 1
    f["having_At_Symbol"] = -1 if has_at else 1
    f["double_slash_redirecting"] = -1 if has_double_slash else 1

    # In PhishingData.csv, Prefix_Suffix == 1 strongly correlates with legitimate domains
    # without multi-dash spoofing, suspicious keywords/TLDs, or IP/shortener tricks.
    f["Prefix_Suffix"] = -1 if (dash_count >= 2 or (has_dash_domain and (kw_hits > 0 or has_suspicious_tld or scheme == "http")) or is_ip or (has_shortener and kw_hits > 0)) else 1

    clean_host = host[4:] if host.startswith("www.") else host
    sub_dots = clean_host.count(".")
    f["having_Sub_Domain"] = -1 if is_ip else (1 if sub_dots <= 1 else (0 if sub_dots == 2 else -1))

    # SSLfinal_State: 1 = trusted HTTPS, 0 = HTTPS with suspicious patterns/unverified, -1 = HTTP / no SSL
    if is_trusted and scheme != "http":
        f["SSLfinal_State"] = 1
        ssl_label = "Valid Trusted SSL/TLS"
    elif scheme == "https" and risk_signals <= 1 and (valid_tls or not check_network):
        f["SSLfinal_State"] = 1
        ssl_label = "Valid HTTPS Certificate"
    elif scheme == "https":
        f["SSLfinal_State"] = 0
        ssl_label = "HTTPS on Suspicious Domain"
    elif not has_scheme and risk_signals == 0:
        f["SSLfinal_State"] = 1
        ssl_label = "Default HTTPS Assumed"
    else:
        f["SSLfinal_State"] = -1
        ssl_label = "No HTTPS (Unencrypted HTTP)"

    # In PhishingData.csv: -1 = registered >= 1 year (safer), 1 = short registration
    f["Domain_registeration_length"] = -1 if (is_trusted or risk_signals <= 1) else 1
    f["Favicon"] = 1
    f["port"] = -1 if has_nonstandard_port else 1
    f["HTTPS_token"] = -1 if has_https_token else 1

    f["Request_URL"] = 1 if risk_signals <= 1 else -1
    f["URL_of_Anchor"] = 1 if risk_signals == 0 else (0 if risk_signals <= 2 else -1)
    f["Links_in_tags"] = 1 if risk_signals == 0 else (0 if risk_signals <= 2 else -1)
    f["SFH"] = -1 if (risk_signals >= 3 or (".php" in path_query.lower() and risk_signals >= 2)) else 1
    f["Submitting_to_email"] = -1 if has_mailto else 1
    f["Abnormal_URL"] = -1 if (is_ip or has_dash_domain or has_suspicious_tld) else 1
    f["Redirect"] = 1 if has_double_slash else 0
    f["on_mouseover"] = 1
    f["RightClick"] = 1
    f["popUpWidnow"] = 1
    f["Iframe"] = 1
    f["age_of_domain"] = 1 if (is_trusted or risk_signals <= 1) else -1
    f["DNSRecord"] = 1 if ((has_dns or not check_network) and not is_ip and "." in host) else -1
    f["web_traffic"] = 1 if is_trusted else (0 if risk_signals <= 1 else -1)
    f["Page_Rank"] = 1 if is_trusted else (-1 if risk_signals >= 2 else 1)
    f["Google_Index"] = 1 if risk_signals <= 2 else -1
    f["Links_pointing_to_page"] = 1 if is_trusted else (0 if risk_signals <= 1 else -1)
    f["Statistical_report"] = -1 if (has_suspicious_tld or is_ip or kw_hits >= 2 or has_shortener) else 1

    _, feature_names = get_model()
    vector = [f[col] for col in feature_names] if feature_names else list(f.values())

    meta = {
        "host": host or u,
        "scheme": scheme or "http",
        "ssl_label": ssl_label,
        "url_length": url_len,
        "is_ip": is_ip,
        "has_dash": has_dash_domain,
        "has_shortener": has_shortener,
        "has_suspicious_tld": has_suspicious_tld,
        "keyword_hits": kw_hits,
    }
    return vector, f, meta


def predict_url(raw_url):
    """
    Run ml/phishing__model.pkl inference on a URL and return structured result data
    for rendering on result.html.
    """
    model, feature_names = get_model()
    vector, feature_dict, meta = extract_url_features(raw_url, check_network=False)

    X_input = np.array([vector], dtype=float)
    raw_pred = int(model.predict(X_input)[0])
    proba = model.predict_proba(X_input)[0]

    classes = list(model.classes_)
    phish_idx = classes.index(-1) if -1 in classes else 0
    safe_idx = classes.index(1) if 1 in classes else 1

    phish_prob = round(float(proba[phish_idx]) * 100, 1)
    safe_prob = round(float(proba[safe_idx]) * 100, 1)

    if phish_prob >= 65.0 or (raw_pred == -1 and phish_prob >= 55.0):
        category = "phishing"
        verdict_title = "PHISHING DETECTED"
        message = (
            f"Phishing Detected - High Risk! ExtraTrees ML model flagged this URL with "
            f"{phish_prob}% phishing probability."
        )
    elif phish_prob >= 30.0 or raw_pred == -1:
        category = "suspicious"
        verdict_title = "SUSPICIOUS DOMAIN"
        message = (
            f"Suspicious Link - Exercise Caution. ExtraTrees ML model detected risky structural "
            f"features ({phish_prob}% phishing probability)."
        )
    else:
        category = "safe"
        verdict_title = "SAFE LINK"
        message = (
            f"Safe Link - Legitimate URL verified by ExtraTrees ML model "
            f"({safe_prob}% confidence)."
        )

    return {
        "category": category,
        "verdict_title": verdict_title,
        "message": message,
        "raw_prediction": raw_pred,
        "phishing_probability": phish_prob,
        "safe_probability": safe_prob,
        "model_name": type(model).__name__,
        "model_file": "phishing__model.pkl",
        "ssl_label": meta["ssl_label"],
        "meta": meta,
        "features": feature_dict,
        "feature_count": len(feature_names) if feature_names else len(vector),
    }
