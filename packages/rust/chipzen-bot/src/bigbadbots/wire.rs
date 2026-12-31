//! Strict readers for one JSON object of the Big Bad Bots dialect.
//!
//! Protocol section 4: every integer is a JSON integer (`12.0` is not one) and
//! every float is finite. A missing or mistyped field is an error that names
//! the field, never a silent default.

use serde_json::{Map, Value};
use std::collections::BTreeMap;

/// A Big Bad Bots payload is missing a required field, or one is mistyped.
/// The text names the field.
#[derive(Debug, Clone, PartialEq, Eq, thiserror::Error)]
#[error("{0}")]
pub struct StateParseError(pub(crate) String);

type Result<T> = std::result::Result<T, StateParseError>;

/// One JSON object, and where in the message it is (for the errors).
pub(crate) struct Object<'a> {
    fields: &'a Map<String, Value>,
    pub(crate) at: String,
}

/// The longest value an error quotes, in characters.
const MAX_QUOTED: usize = 200;

fn fail<T>(at: &str, key: &str, expected: &str, value: &Value) -> Result<T> {
    let mut got = value.to_string();
    if got.chars().count() > MAX_QUOTED {
        got = got.chars().take(MAX_QUOTED).collect::<String>() + "...";
    }
    Err(StateParseError(format!(
        "{at}.{key}: expected {expected}, got {got}"
    )))
}

fn finite(value: &Value) -> Option<f64> {
    value.as_f64().filter(|number| number.is_finite())
}

impl<'a> Object<'a> {
    /// `value` itself as an object; `at` names it.
    pub(crate) fn new(value: &'a Value, at: &str) -> Result<Self> {
        match value {
            Value::Object(fields) => Ok(Self {
                fields,
                at: at.to_string(),
            }),
            _ => Err(StateParseError(format!("{at}: expected an object"))),
        }
    }

    pub(crate) fn has(&self, key: &str) -> bool {
        self.fields.contains_key(key)
    }

    pub(crate) fn fail<T>(&self, key: &str, expected: &str) -> Result<T> {
        fail(&self.at, key, expected, &self.fields[key])
    }

    pub(crate) fn value(&self, key: &str) -> Result<&'a Value> {
        self.fields.get(key).ok_or_else(|| {
            StateParseError(format!("{}: missing required field \"{key}\"", self.at))
        })
    }

    /// The field through `read`, or an error saying what was `expected`.
    fn typed<T>(
        &self,
        key: &str,
        expected: &str,
        read: impl Fn(&'a Value) -> Option<T>,
    ) -> Result<T> {
        let value = self.value(key)?;
        match read(value) {
            Some(typed) => Ok(typed),
            None => fail(&self.at, key, expected, value),
        }
    }

    pub(crate) fn int(&self, key: &str) -> Result<i64> {
        self.typed(key, "an integer", Value::as_i64)
    }

    pub(crate) fn opt_int(&self, key: &str) -> Result<Option<i64>> {
        self.typed(key, "an integer or null", |value| match value {
            Value::Null => Some(None),
            _ => value.as_i64().map(Some),
        })
    }

    pub(crate) fn number(&self, key: &str) -> Result<f64> {
        self.typed(key, "a finite number", finite)
    }

    pub(crate) fn boolean(&self, key: &str) -> Result<bool> {
        self.typed(key, "a boolean", Value::as_bool)
    }

    pub(crate) fn string(&self, key: &str) -> Result<String> {
        self.typed(key, "a string", |value| value.as_str().map(String::from))
    }

    pub(crate) fn opt_string(&self, key: &str) -> Result<Option<String>> {
        self.typed(key, "a string or null", |value| match value {
            Value::Null => Some(None),
            _ => value.as_str().map(|text| Some(text.to_string())),
        })
    }

    pub(crate) fn list(&self, key: &str) -> Result<Vec<Value>> {
        self.typed(key, "an array", |value| value.as_array().cloned())
    }

    fn list_of<T>(
        &self,
        key: &str,
        expected: &str,
        read: impl Fn(&'a Value) -> Option<T>,
    ) -> Result<Vec<T>> {
        self.typed(key, expected, |value| {
            value.as_array()?.iter().map(&read).collect()
        })
    }

    pub(crate) fn strings(&self, key: &str) -> Result<Vec<String>> {
        self.list_of(key, "an array of strings", |value| {
            value.as_str().map(String::from)
        })
    }

    pub(crate) fn ints(&self, key: &str) -> Result<Vec<i64>> {
        self.list_of(key, "an array of integers", Value::as_i64)
    }

    pub(crate) fn numbers(&self, key: &str) -> Result<Vec<f64>> {
        self.list_of(key, "an array of finite numbers", finite)
    }

    pub(crate) fn nulls(&self, key: &str) -> Result<Vec<()>> {
        self.list_of(key, "an array of null", Value::as_null)
    }

    pub(crate) fn number_map(&self, key: &str) -> Result<BTreeMap<String, f64>> {
        self.typed(key, "an object of finite numbers", |value| {
            let entries = value.as_object()?.iter();
            entries
                .map(|(name, number)| Some((name.clone(), finite(number)?)))
                .collect()
        })
    }

    pub(crate) fn object(&self, key: &str) -> Result<Object<'a>> {
        let fields = self.typed(key, "an object", Value::as_object)?;
        Ok(Object {
            fields,
            at: format!("{}.{key}", self.at),
        })
    }

    /// The array of objects `key`, each through `read`.
    pub(crate) fn objects<T>(
        &self,
        key: &str,
        read: impl Fn(&Object<'a>) -> Result<T>,
    ) -> Result<Vec<T>> {
        let items = self.list_of(key, "an array of objects", Value::as_object)?;
        let mut parsed = Vec::with_capacity(items.len());
        for (i, fields) in items.into_iter().enumerate() {
            let at = format!("{}.{key}[{i}]", self.at);
            parsed.push(read(&Object { fields, at })?);
        }
        Ok(parsed)
    }
}
