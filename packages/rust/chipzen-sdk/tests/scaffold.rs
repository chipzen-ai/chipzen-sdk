use chipzen_sdk::{
    scaffold_bigbadbots_bot, scaffold_bot, ScaffoldOptions, _DOCKERFILE_TEMPLATE_FOR_TEST,
};
use std::fs;
use std::path::PathBuf;
use tempfile::tempdir;

#[test]
fn scaffold_creates_project_directory() {
    let parent = tempdir().unwrap();
    let opts = ScaffoldOptions {
        parent_dir: Some(parent.path().to_path_buf()),
    };
    let dir = scaffold_bot("alpha_bot", &opts).unwrap();
    assert_eq!(dir, parent.path().join("alpha_bot"));
    assert!(dir.is_dir());
}

#[test]
fn scaffold_emits_all_expected_files() {
    let parent = tempdir().unwrap();
    let opts = ScaffoldOptions {
        parent_dir: Some(parent.path().to_path_buf()),
    };
    let dir = scaffold_bot("beta_bot", &opts).unwrap();
    for name in [
        "Cargo.toml",
        "src/main.rs",
        "Dockerfile",
        ".dockerignore",
        ".gitignore",
        "README.md",
    ] {
        assert!(dir.join(name).is_file(), "missing scaffolded file: {name}");
    }
}

#[test]
fn no_starter_lets_an_old_upload_into_the_image() {
    let parent = tempdir().unwrap();
    let opts = ScaffoldOptions {
        parent_dir: Some(parent.path().to_path_buf()),
    };
    let starters = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../starters");
    for dir in [
        scaffold_bot("poker_bot", &opts).unwrap(),
        scaffold_bigbadbots_bot("fighter_bot", &opts).unwrap(),
        starters.join("rust"),
        starters.join("bigbadbots/rusher"),
    ] {
        let text = fs::read_to_string(dir.join(".dockerignore")).unwrap();
        let lines: Vec<&str> = text.lines().collect();
        for line in [".git/", ".venv/", "*.tar", "*.tar.gz", "*.tgz", "*.zip"] {
            assert!(lines.contains(&line), "{}: {line}", dir.display());
        }
    }
}

#[test]
fn scaffolded_cargo_toml_depends_on_chipzen_bot() {
    let parent = tempdir().unwrap();
    let opts = ScaffoldOptions {
        parent_dir: Some(parent.path().to_path_buf()),
    };
    let dir = scaffold_bot("gamma_bot", &opts).unwrap();
    let cargo_toml = fs::read_to_string(dir.join("Cargo.toml")).unwrap();
    assert!(cargo_toml.contains("name = \"gamma_bot\""));
    assert!(cargo_toml.contains("chipzen-bot"));
    assert!(cargo_toml.contains("edition = \"2021\""));
    assert!(cargo_toml.contains("tokio"));
}

#[test]
fn scaffolded_main_rs_implements_bot() {
    let parent = tempdir().unwrap();
    let opts = ScaffoldOptions {
        parent_dir: Some(parent.path().to_path_buf()),
    };
    let dir = scaffold_bot("delta_bot", &opts).unwrap();
    let source = fs::read_to_string(dir.join("src").join("main.rs")).unwrap();
    assert!(source.contains("use chipzen_bot::"));
    assert!(source.contains("impl Bot for"));
    assert!(source.contains("fn decide"));
    assert!(source.contains("#[tokio::main]"));
    assert!(source.contains("run_bot"));
}

#[test]
fn scaffold_rejects_invalid_project_names() {
    let parent = tempdir().unwrap();
    let opts = ScaffoldOptions {
        parent_dir: Some(parent.path().to_path_buf()),
    };
    assert!(scaffold_bot("has spaces", &opts).is_err());
    assert!(scaffold_bot("with/slash", &opts).is_err());
    assert!(scaffold_bot("", &opts).is_err());
}

#[test]
fn scaffold_rejects_names_that_cargo_refuses() {
    let parent = tempdir().unwrap();
    let opts = ScaffoldOptions {
        parent_dir: Some(parent.path().to_path_buf()),
    };
    let cases = [
        ("2bad", "starts with a digit"),
        ("-bad", "starts with a dash"),
        ("fn", "reserved"),
        ("test", "reserved"),
    ];
    for (name, reason) in cases {
        let err = scaffold_bot(name, &opts).expect_err(name).to_string();
        assert!(err.contains(name) && err.contains(reason), "{err}");
        assert!(!parent.path().join(name).exists());
    }
    for name in ["bot2", "_bot", "my-bot", "test_bot"] {
        scaffold_bot(name, &opts).expect(name);
    }
}

#[test]
fn scaffold_refuses_to_clobber_existing_directory() {
    let parent = tempdir().unwrap();
    let opts = ScaffoldOptions {
        parent_dir: Some(parent.path().to_path_buf()),
    };
    scaffold_bot("epsilon_bot", &opts).unwrap();
    let err = scaffold_bot("epsilon_bot", &opts).unwrap_err();
    assert!(format!("{err}").contains("already exists"));
}

#[test]
fn scaffolded_dockerfile_is_ip_protected_multistage_build() {
    let parent = tempdir().unwrap();
    let opts = ScaffoldOptions {
        parent_dir: Some(parent.path().to_path_buf()),
    };
    let dir = scaffold_bot("zeta_bot", &opts).unwrap();
    let dockerfile = fs::read_to_string(dir.join("Dockerfile")).unwrap();
    // Both stages on one Debian release, or the binary may not start.
    assert!(dockerfile.contains("FROM rust:1-slim-bookworm AS builder"));
    assert!(dockerfile.contains("cargo build --release --bin bot"));
    assert!(dockerfile.contains("rm -rf src/ target/ Cargo.toml"));
    assert!(dockerfile.contains("FROM debian:12-slim"));
    assert!(dockerfile.contains("COPY --from=builder /build/bot /bot/bot"));
}

#[test]
fn scaffolded_dockerfile_is_byte_identical_to_canonical_starter() {
    // The scaffold and the canonical starter MUST stay in sync — both
    // are user-facing surfaces that document the same build recipe. If
    // this test fails, update one to match the other (or update the
    // shared template in scaffold.rs and re-mirror it to the starter).
    let starter_dockerfile_path = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("..")
        .join("starters")
        .join("rust")
        .join("Dockerfile");
    let starter_dockerfile = fs::read_to_string(&starter_dockerfile_path).unwrap_or_else(|e| {
        panic!(
            "could not read canonical starter Dockerfile at {}: {e}",
            starter_dockerfile_path.display()
        )
    });
    assert_eq!(
        starter_dockerfile, _DOCKERFILE_TEMPLATE_FOR_TEST,
        "scaffold's emitted Dockerfile drifted from the canonical starter Dockerfile"
    );
}

#[test]
fn scaffolded_cargo_toml_names_binary_bot_for_dockerfile_compatibility() {
    let parent = tempdir().unwrap();
    let opts = ScaffoldOptions {
        parent_dir: Some(parent.path().to_path_buf()),
    };
    let dir = scaffold_bot("eta_bot", &opts).unwrap();
    let cargo_toml = fs::read_to_string(dir.join("Cargo.toml")).unwrap();
    assert!(
        cargo_toml.contains("[[bin]]") && cargo_toml.contains("name = \"bot\""),
        "scaffolded Cargo.toml must name its binary `bot` so the Dockerfile's `cp target/release/bot ...` works"
    );
}

#[test]
fn init_prints_both_ways_to_play() {
    let parent = tempdir().unwrap();
    let output = std::process::Command::new(env!("CARGO_BIN_EXE_chipzen-sdk"))
        .args(["init", "next_steps_bot", "--dir"])
        .arg(parent.path())
        .output()
        .unwrap();
    assert!(output.status.success());
    let out = String::from_utf8(output.stdout).unwrap();
    assert!(out.contains("docker build --platform linux/amd64 -t next_steps_bot:v1 ."));
    assert!(out.contains("pkg-config libssl-dev"));
    let warned = |text: &str| {
        text.find("PowerShell corrupts the archive").unwrap()
            < text.find("docker save next").unwrap()
    };
    assert!(warned(&out));
    let readme = parent.path().join("next_steps_bot").join("README.md");
    assert!(warned(&fs::read_to_string(readme).unwrap()));
    assert!(out.contains("run-external"));
    assert!(out.contains("chipzen.toml") && out.contains("[external_api]"));
    let ignored =
        fs::read_to_string(parent.path().join("next_steps_bot").join(".gitignore")).unwrap();
    assert!(ignored.lines().any(|l| l == "chipzen.toml"));
}

/// Docker refuses capitals in an image name.
#[test]
fn docker_commands_are_lower_case() {
    let parent = tempdir().unwrap();
    let output = std::process::Command::new(env!("CARGO_BIN_EXE_chipzen-sdk"))
        .args(["init", "MyBot", "--dir"])
        .arg(parent.path())
        .output()
        .unwrap();
    let readme = fs::read_to_string(parent.path().join("MyBot").join("README.md")).unwrap();
    for text in [String::from_utf8(output.stdout).unwrap(), readme] {
        assert!(text.contains("-t mybot:v1 ."), "{text}");
        assert!(text.contains("docker save mybot:v1 |"), "{text}");
    }
    let ignored = fs::read_to_string(parent.path().join("MyBot").join(".gitignore")).unwrap();
    assert!(ignored.lines().any(|l| l == "*.tar.gz"));
}

/// The test `init` writes compiles and passes in the new project.
#[test]
fn cargo_test_works_in_a_new_project() {
    let parent = tempdir().unwrap();
    let opts = ScaffoldOptions {
        parent_dir: Some(parent.path().to_path_buf()),
    };
    let dir = scaffold_bot("tested_bot", &opts).unwrap();
    // This repo's chipzen-bot, not the published one.
    let sdk = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("..")
        .join("chipzen-bot");
    let mut manifest = fs::read_to_string(dir.join("Cargo.toml")).unwrap();
    manifest += &format!("\n[patch.crates-io]\nchipzen-bot = {{ path = {sdk:?} }}\n");
    fs::write(dir.join("Cargo.toml"), manifest).unwrap();
    let output = std::process::Command::new(env!("CARGO"))
        .arg("test")
        .current_dir(&dir)
        .env("CARGO_TARGET_DIR", dir.join("target"))
        .output()
        .unwrap();
    let out = String::from_utf8_lossy(&output.stdout);
    let err = String::from_utf8_lossy(&output.stderr);
    assert!(output.status.success(), "{out}\n{err}");
    assert!(out.contains("1 passed"), "{out}");

    // The bot itself, with a line to log and nobody who reads it.
    let built = std::process::Command::new(env!("CARGO"))
        .arg("build")
        .current_dir(&dir)
        .env("CARGO_TARGET_DIR", dir.join("target"))
        .output()
        .unwrap();
    assert!(built.status.success());
    let name = format!("bot{}", std::env::consts::EXE_SUFFIX);
    let mut bot = std::process::Command::new(dir.join("target").join("debug").join(name))
        .args(["run-external", "--unknown-flag"])
        .current_dir(&dir)
        .env_clear() // No token, so it ends by itself.
        .env("HOME", &dir)
        .stderr(closed_pipe())
        .spawn()
        .unwrap();
    // The error for the missing token, not a panic (101).
    assert_eq!(bot.wait().unwrap().code(), Some(1));
}

/// A pipe that nobody reads.
fn closed_pipe() -> std::process::Stdio {
    let mut reader = std::process::Command::new(env!("CARGO"))
        .arg("--version")
        .stdin(std::process::Stdio::piped())
        .stdout(std::process::Stdio::null())
        .spawn()
        .unwrap();
    let pipe = reader.stdin.take().unwrap();
    reader.wait().unwrap();
    pipe.into()
}

/// `eprintln!` and `println!` panic when nobody reads the output any more. What
/// a builder starts from must not have them, except in its tests.
#[test]
fn no_starter_prints_with_a_macro_that_can_panic() {
    let parent = tempdir().unwrap();
    let opts = ScaffoldOptions {
        parent_dir: Some(parent.path().to_path_buf()),
    };
    let mut folders = vec![
        scaffold_bot("poker_bot", &opts).unwrap(),
        scaffold_bigbadbots_bot("fight_bot", &opts).unwrap(),
    ];
    let starters = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../starters");
    folders.push(starters.join("rust"));
    folders.push(starters.join("../../../examples/reference-bot-rust"));
    folders.push(starters.join("bigbadbots").join("rusher"));
    for folder in folders {
        for file in fs::read_dir(folder.join("src")).unwrap() {
            let path = file.unwrap().path();
            let source = fs::read_to_string(&path).unwrap();
            let bot = source.split("#[cfg(test)]").next().unwrap();
            for macro_name in ["print!", "println!", "dbg!"] {
                assert!(!bot.contains(macro_name), "{macro_name} in {path:?}");
            }
        }
    }
}
