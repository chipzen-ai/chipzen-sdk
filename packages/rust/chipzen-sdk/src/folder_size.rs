//! How much of a bot folder can get into the image: for the `size` check of
//! `chipzen-sdk validate`.
//!
//! Counted is every file that `.dockerignore` lets through, except `.git`,
//! `.venv`, `target` and archives in the bot folder itself. An archive there is
//! nearly always the finished upload; one in a subfolder counts. A bot that needs one of these in its image says so, and
//! then it counts: a `COPY` or `ADD` line of the Dockerfile names it (`COPY
//! tables.zip ./`, not just `COPY . .`), or a `!` line of `.dockerignore` takes
//! it back in.
//!
//! The Python and JavaScript SDKs have the same rule (`folder_size.py` and
//! `folder_size.ts`), and `packages/common/folder_size_cases.json` tests all
//! three. Only `target` is this SDK's own: the image builds the bot anew.

use crate::bigbadbots_dockerfile::{copy_operands, instructions};
use anyhow::{Context, Result};
use std::fs;
use std::path::Path;

/// Left out unless something names them, as lines of a `.dockerignore`. The
/// archives are files in the bot folder itself.
const FOLDERS: [&str; 3] = ["**/.git", "**/.venv", "**/target"];
const ARCHIVES: [&str; 4] = ["*.tar", "*.tar.gz", "*.tgz", "*.zip"];

/// One line of a `.dockerignore`.
struct Rule {
    takes_back: bool,
    pieces: Vec<String>,
}

impl Rule {
    /// `None` for a comment and for a line that names nothing.
    fn new(line: &str) -> Option<Self> {
        let line = line.trim();
        if line.starts_with('#') {
            return None;
        }
        let pattern = line.strip_prefix('!');
        let mut pieces = pieces(pattern.unwrap_or(line).trim());
        // `**.json` is `**/*.json`, and `data**` is `data*` with all that is in it.
        pieces = pieces
            .into_iter()
            .flat_map(|piece| match piece.strip_prefix("**") {
                Some("") => vec![piece],
                Some(rest) => vec!["**".to_string(), format!("*{rest}")],
                None => vec![piece.replace("**", "*")],
            })
            .collect();
        (!pieces.is_empty()).then_some(Self {
            takes_back: pattern.is_some(),
            pieces,
        })
    }
}

fn rules<'a>(lines: impl IntoIterator<Item = &'a str>) -> Vec<Rule> {
    lines.into_iter().filter_map(Rule::new).collect()
}

/// The parts of a path, without `.` and with `..` resolved.
fn pieces(path: &str) -> Vec<String> {
    let mut out: Vec<String> = Vec::new();
    for piece in path.split('/') {
        match piece {
            "" | "." => {}
            ".." => {
                out.pop();
            }
            _ => out.push(piece.to_string()),
        }
    }
    out
}

/// Whether the pattern matches the path or a folder it is in.
fn matches(pattern: &[String], path: &[String]) -> bool {
    match pattern.split_first() {
        None => true,
        Some((first, rest)) if first == "**" => {
            // `data/**` is what is in the folder, not the folder.
            let least = usize::from(rest.is_empty());
            (least..=path.len()).any(|skipped| matches(rest, &path[skipped..]))
        }
        Some((first, rest)) => path.split_first().is_some_and(|(name, below)| {
            let (first, name): (Vec<char>, Vec<char>) =
                (first.chars().collect(), name.chars().collect());
            matches_name(&first, &name) && matches(rest, below)
        }),
    }
}

/// `*`, `?` and `[a-z]` in one part of a path.
fn matches_name(pattern: &[char], name: &[char]) -> bool {
    let Some((first, rest)) = pattern.split_first() else {
        return name.is_empty();
    };
    if *first == '*' {
        return (0..=name.len()).any(|skipped| matches_name(rest, &name[skipped..]));
    }
    let Some((letter, after)) = name.split_first() else {
        return false;
    };
    match (*first, rest.iter().skip(1).position(|c| *c == ']')) {
        ('?', _) => matches_name(rest, after),
        ('[', Some(end)) => {
            let set = &rest[..=end];
            let (not, set) = match set.strip_prefix(&['^']) {
                Some(others) if !others.is_empty() => (true, others),
                _ => (false, set),
            };
            in_set(set, *letter) != not && matches_name(&rest[end + 2..], after)
        }
        _ => first == letter && matches_name(rest, after),
    }
}

/// Whether `letter` is in the `a-z_` of `[a-z_]`.
fn in_set(set: &[char], letter: char) -> bool {
    match set {
        [from, '-', to, rest @ ..] => (*from..=*to).contains(&letter) || in_set(rest, letter),
        [one, rest @ ..] => *one == letter || in_set(rest, letter),
        [] => false,
    }
}

/// Whether the rules leave out `path`. The last one that matches decides.
fn is_left_out<'a>(rules: impl DoubleEndedIterator<Item = &'a Rule>, path: &[String]) -> bool {
    rules
        .rev()
        .find(|rule| matches(&rule.pieces, path))
        .is_some_and(|rule| !rule.takes_back)
}

/// The folders and archives above that a COPY or ADD names, as `!` lines.
fn named_in_dockerfile(dir: &Path) -> Vec<Rule> {
    let usual = rules(FOLDERS.into_iter().chain(ARCHIVES));
    let text = fs::read(dir.join("Dockerfile")).unwrap_or_default();
    let mut out = Vec::new();
    for copy in instructions(&String::from_utf8_lossy(&text)) {
        let (flags, mut sources) = copy_operands(&copy.args);
        sources.pop(); // where it goes
        if !["COPY", "ADD"].contains(&copy.keyword.as_str())
            || flags.iter().any(|flag| flag.starts_with("--from"))
        {
            continue;
        }
        let sources = sources.iter().map(|source| pieces(source));
        out.extend(
            sources
                .filter(|pieces| is_left_out(usual.iter(), pieces))
                .map(|pieces| Rule {
                    takes_back: true,
                    pieces,
                }),
        );
    }
    out
}

/// The `.dockerignore` that Docker uses: one named after the Dockerfile comes first.
fn ignore_rules(dir: &Path) -> Vec<Rule> {
    let own = fs::read(dir.join("Dockerfile.dockerignore"));
    let text = own.or_else(|_| fs::read(dir.join(".dockerignore")));
    rules(String::from_utf8_lossy(&text.unwrap_or_default()).lines())
}

/// What [`folder_size`] finds.
#[derive(Debug, Default, PartialEq, Eq)]
pub struct FolderSize {
    /// The bytes that count.
    pub total: u64,
    /// The archives that do not count.
    pub archives: Vec<String>,
}

struct Walk {
    folders: Vec<Rule>,
    archives: Vec<Rule>,
    after: Vec<Rule>,
    found: FolderSize,
}

impl Walk {
    fn folder(&mut self, dir: &Path, above: &[String]) -> Result<()> {
        let reading = || format!("reading {}", dir.display());
        for entry in fs::read_dir(dir).with_context(reading)? {
            let entry = entry?;
            let mut path = above.to_vec();
            path.push(entry.file_name().to_string_lossy().into_owned());
            let left_out = is_left_out(self.folders.iter().chain(&self.after), &path);
            // A symbolic link is neither a file nor a folder here. Docker does
            // not follow it either.
            let kind = entry.file_type()?;
            if kind.is_dir() {
                // With a `!` line, a folder that is left out can still hold a
                // file that is not.
                if !left_out || self.after.iter().any(|rule| rule.takes_back) {
                    self.folder(&entry.path(), &path)?;
                }
            } else if kind.is_file() {
                let usual = self.folders.iter().chain(&self.archives);
                let is_upload =
                    above.is_empty() && is_left_out(usual.chain(&self.after), &path) && !left_out;
                if is_upload {
                    self.found.archives.push(path.join("/"));
                } else if !left_out {
                    let size = entry.metadata()?.len();
                    self.found.total = self.found.total.saturating_add(size);
                }
            }
        }
        Ok(())
    }
}

/// The bytes that count, and the archives that do not.
///
/// # Errors
///
/// A folder or file that cannot be read.
pub fn folder_size(dir: &Path) -> Result<FolderSize> {
    let mut after = named_in_dockerfile(dir);
    after.extend(ignore_rules(dir));
    let mut walk = Walk {
        folders: rules(FOLDERS),
        archives: rules(ARCHIVES),
        after,
        found: FolderSize::default(),
    };
    walk.folder(dir, &[])?;
    walk.found.archives.sort();
    Ok(walk.found)
}

/// What the result says about the archives that do not count.
pub(crate) fn archives_note(archives: &[String]) -> String {
    if archives.is_empty() {
        return String::new();
    }
    let names = archives[..archives.len().min(3)].join(", ");
    let more = match archives.len() {
        0..=3 => String::new(),
        n => format!(" and {} more", n - 3),
    };
    format!(". Not counted: {names}{more} (if your image needs it, name it in a COPY line)")
}
