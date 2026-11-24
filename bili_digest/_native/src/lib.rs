//! kb_native —— bili-digest 的纯计算加速内核
//!
//! 只承载无副作用、不写库、不依赖切词口径的纯函数。
//! 每个函数都有 Python 等价实现作为 fallback，缺失本扩展时功能完全一致。

use pyo3::prelude::*;
use pyo3::types::{PyFloat, PyInt, PyString};
use md5::{Digest, Md5};

/// platform:item_id —— 冒号分隔，某些平台 id 含斜杠，冒号在已知 id 里安全。
#[pyfunction]
fn make_uid(platform: &str, item_id: &str) -> String {
    let mut s = String::with_capacity(platform.len() + item_id.len() + 1);
    s.push_str(platform);
    s.push(':');
    s.push_str(item_id);
    s
}

/// partition(":") 语义：没有冒号时 item_id 为空。
#[pyfunction]
fn parse_uid(uid: &str) -> (String, String) {
    match uid.find(':') {
        Some(i) => (uid[..i].to_string(), uid[i + 1..].to_string()),
        None => (uid.to_string(), String::new()),
    }
}

/// 从 uid 或裸 id 取 item_id：partition 后 item_id 为空则回落到原串。
#[pyfunction]
fn bare_id(raw: &str) -> String {
    match raw.find(':') {
        Some(i) => {
            let platform = &raw[..i];
            let item = &raw[i + 1..];
            if item.is_empty() { platform.to_string() } else { item.to_string() }
        }
        None => raw.to_string(),
    }
}

/// 实义字符数：汉字基本区 / ASCII 字母数字。
/// 与 Python 侧 re.compile(r"[\u4e00-\u9fffA-Za-z0-9]").findall 同口径。
#[pyfunction]
fn info_len(text: &str) -> usize {
    text.chars()
        .filter(|c| {
            c.is_ascii_alphanumeric() || (('\u{4e00}'..='\u{9fff}').contains(c))
        })
        .count()
}

/// 模拟 Python 对标量的 str()：None / int / float / 其他(原样)。
/// float 已在调用侧做过「整值还原 int」，所以这里只处理非整值 float。
fn py_scalar_str(v: &Bound<'_, PyAny>) -> PyResult<String> {
    if v.is_none() {
        return Ok("None".to_string());
    }
    if let Ok(s) = v.downcast::<PyString>() {
        return Ok(s.to_str()?.to_string());
    }
    if let Ok(i) = v.downcast::<PyInt>() {
        return Ok(i.to_string());
    }
    if let Ok(f) = v.downcast::<PyFloat>() {
        let x = f.value();
        return Ok(format_float_py(x));
    }
    // 其它类型：Python 的 f-string 会调 str()，这里用 repr 兜底。
    Ok(v.str()?.to_str()?.to_string())
}

/// Python float repr 的常用子集：普通十进制用最短表示，整值补 .0。
/// 本项目 offset_sec / seq 都是小数值，不触发指数表示法。
fn format_float_py(x: f64) -> String {
    if x.is_nan() { return "nan".to_string(); }
    if x.is_infinite() {
        return if x.is_sign_negative() { "-inf".to_string() } else { "inf".to_string() };
    }
    // Rust 的 Display 已是 shortest round-trip；整值需补 .0 对齐 Python。
    let s = format!("{}", x);
    if !s.contains('.') && !s.contains('e') && !s.contains('E') {
        format!("{}.0", s)
    } else {
        s
    }
}

/// 内容块指纹：md5(f"{kind}|{offset_sec}|{seq}|{text}")。
/// offset_sec 的「整值浮点还原 int」与 Python 逐字节一致。
#[pyfunction]
#[pyo3(signature = (kind, text, offset_sec=None, seq=None))]
fn block_hash(
    kind: &str,
    text: &str,
    offset_sec: Option<&Bound<'_, PyAny>>,
    seq: Option<&Bound<'_, PyAny>>,
) -> PyResult<String> {
    let off_s = match offset_sec {
        Some(v) => normalize_offset(v)?,
        None => "None".to_string(),
    };
    let seq_s = match seq {
        Some(v) => py_scalar_str(v)?,
        None => "None".to_string(),
    };
    let joined = format!("{}|{}|{}|{}", kind, off_s, seq_s, text);
    let mut h = Md5::new();
    h.update(joined.as_bytes());
    Ok(format!("{:x}", h.finalize()))
}

/// offset_sec：float(offset) 后若等于其 int 则渲染为整数，否则为 float；
/// 不可转 float 的保持原字符串。与 Python 还原逻辑同源。
fn normalize_offset(v: &Bound<'_, PyAny>) -> PyResult<String> {
    if v.is_none() { return Ok("None".to_string()); }
    if let Ok(s) = v.downcast::<PyString>() {
        let raw = s.to_str()?;
        if let Ok(f) = raw.parse::<f64>() {
            return Ok(normalize_float(f));
        }
        return Ok(raw.to_string());
    }
    if let Ok(i) = v.downcast::<PyInt>() {
        return Ok(i.to_string());
    }
    if let Ok(f) = v.downcast::<PyFloat>() {
        return Ok(normalize_float(f.value()));
    }
    Ok(v.str()?.to_str()?.to_string())
}

fn normalize_float(f: f64) -> String {
    let i = f.trunc();
    if f == i && f.is_finite() && i.abs() < 9_007_199_254_740_992.0 {
        format!("{}", i as i64)
    } else {
        format_float_py(f)
    }
}

/// 归一化：去空白与中英标点、把连续 >=3 个相同字符折叠成 1 个。
/// Python 的 re.sub(r"(.)\1{2,}", r"\1") 用手写遍历等价实现（Rust 正则无反向引用）。
#[pyfunction]
fn norm_text(s: &str) -> String {
    let is_drop = |c: char| -> bool {
        c.is_whitespace()
            || matches!(
                c,
                '，' | '。' | '！' | '？' | '、' | '；' | '：' | ',' | '.' | '!' | '?'
                    | ';' | ':' | '~' | '…' | '《' | '》' | '(' | ')' | '（' | '）'
                    | '[' | ']' | '【' | '】' | '"' | '\'' | '“' | '”' | '‘' | '’'
                    | '-' | '—'
            )
    };
    let cleaned: Vec<char> = s.chars().filter(|c| !is_drop(*c)).collect();
    let mut out = String::with_capacity(cleaned.len());
    let mut i = 0;
    while i < cleaned.len() {
        let c = cleaned[i];
        let mut j = i + 1;
        while j < cleaned.len() && cleaned[j] == c {
            j += 1;
        }
        let run = j - i;
        if run >= 3 {
            out.push(c);
        } else {
            for _ in 0..run {
                out.push(c);
            }
        }
        i = j;
    }
    out
}

/// 短块降权：len(text.strip()) < short_chars ? penalty : 1.0。
/// 阈值与惩罚值由 Python 侧从 weights.toml 传入，避免配置第二来源。
#[pyfunction]
fn short_weight(text: &str, short_chars: usize, short_penalty: f64) -> f64 {
    if text.trim().chars().count() < short_chars {
        short_penalty
    } else {
        1.0
    }
}

/// 相关度断崖：输入已提取好的分数列表，返回 (cut, ratio|None, flat)。
/// min_ratio / min_keep 由 Python 侧传入。
#[pyfunction]
fn cliff(scores: Vec<f64>, min_ratio: f64, min_keep: usize) -> (usize, Option<f64>, bool) {
    let n = scores.len();
    if n < 2 {
        return (n, None, true);
    }
    let ratios: Vec<f64> = (0..n - 1)
        .map(|i| if scores[i] != 0.0 { scores[i + 1] / scores[i] } else { 1.0 })
        .collect();
    let mut mi = 0usize;
    for i in 1..ratios.len() {
        if ratios[i] < ratios[mi] {
            mi = i;
        }
    }
    let r = ratios[mi];
    let flat = r >= 0.85;
    let cut = if r < min_ratio { (mi + 1).max(min_keep) } else { n };
    // round(r, 3) 放 Python 侧做，避免重复实现 Python 的银行家舍入。
    (cut, Some(r), flat)
}

#[pymodule]
fn kb_native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(make_uid, m)?)?;
    m.add_function(wrap_pyfunction!(parse_uid, m)?)?;
    m.add_function(wrap_pyfunction!(bare_id, m)?)?;
    m.add_function(wrap_pyfunction!(info_len, m)?)?;
    m.add_function(wrap_pyfunction!(block_hash, m)?)?;
    m.add_function(wrap_pyfunction!(norm_text, m)?)?;
    m.add_function(wrap_pyfunction!(short_weight, m)?)?;
    m.add_function(wrap_pyfunction!(cliff, m)?)?;
    m.add("__version__", "0.1.0")?;
    Ok(())
}
