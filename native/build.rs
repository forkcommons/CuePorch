fn main() {
    if std::env::var("CARGO_CFG_TARGET_OS").as_deref() != Ok("windows") {
        return;
    }

    let version = env!("CARGO_PKG_VERSION");
    let components = [
        env!("CARGO_PKG_VERSION_MAJOR"),
        env!("CARGO_PKG_VERSION_MINOR"),
        env!("CARGO_PKG_VERSION_PATCH"),
        "0",
    ];
    let numbers = format!("CUEPORCH_VERSION_NUMBERS={}", components.join(","));
    let text = format!("CUEPORCH_VERSION_TEXT=\"{version}\"");
    println!("cargo:rerun-if-changed=windows-version.rc");
    embed_resource::compile("windows-version.rc", [&numbers, &text])
        .manifest_required()
        .expect("compile CuePorch Windows version resource");
}
