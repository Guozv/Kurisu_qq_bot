//! Optional in-process tokenizer for already redacted, noise-stripped, case-folded terms.
use pyo3::prelude::*;
use std::collections::HashSet;

fn terms(s: &str) -> HashSet<&str> {
    let mut out: HashSet<_> = s.split_whitespace().filter(|v| v.chars().count() >= 2).collect();
    let mut last = None;
    let mut ascii = None;
    for (i, c) in s.char_indices() {
        if ('\u{3400}'..='\u{9fff}').contains(&c) {
            if let Some(pos) = last {
                out.insert(&s[pos..i+c.len_utf8()]);
            }
            last = Some(i);
        } else {
            last = None;
        }
        if c.is_ascii_alphanumeric() {
            ascii.get_or_insert(i);
        } else if !matches!(c, '.' | '_' | '+' | '-') {
            if let Some(pos) = ascii.take() {
                if i-pos >= 2 {out.insert(&s[pos..i]);}
            }
        }
    }
    if let Some(pos) = ascii {
        if s.len()-pos >= 2 { out.insert(&s[pos..]); }
    }
    out
}

#[pyfunction]
fn overlaps(py: Python<'_>, documents: Vec<String>, query: String, topic: String) -> Vec<(usize, usize)> {
    py.allow_threads(move || {
        let q=terms(&query);
        let t=terms(&topic);
        documents.iter().map(|d| {
            let tokens=terms(d);
            (tokens.intersection(&q).count(), tokens.intersection(&t).count())
        }).collect()
    })
}

#[pymodule]
fn kurisu_terms(m: &Bound<'_,PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(overlaps,m)?)
}
