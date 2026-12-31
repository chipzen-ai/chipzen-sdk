//! CLI internals for `chipzen-sdk`. Exposed as a library so integration
//! tests can drive `scaffold_bot` and `validate_bot` directly without
//! shelling out to the binary.

mod bigbadbots_dockerfile;
pub mod cli;
#[doc(hidden)] // for the tests
pub mod folder_size;
pub mod package_check;
pub mod scaffold;
pub mod validate;

pub use scaffold::{
    scaffold_bigbadbots_bot, scaffold_bot, ScaffoldOptions, _DOCKERFILE_TEMPLATE_FOR_TEST,
};
pub use validate::{
    check_compiles, validate_bot, Severity, ValidateOptions, ValidationResult,
    DEFAULT_MAX_UPLOAD_BYTES,
};
