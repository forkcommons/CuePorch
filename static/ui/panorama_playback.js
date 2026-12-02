const vertex = `
  attribute vec2 corner;
  varying vec2 screenPoint;
  void main() {
    screenPoint = corner;
    gl_Position = vec4(corner, 0.0, 1.0);
  }
`;
const fragment = `
  precision highp float;
  varying vec2 screenPoint;
  uniform sampler2D frame;
  uniform vec2 viewport;
  uniform vec3 direction;
  uniform float lens;
  uniform float halfSphere;
  uniform int stereo;
  const float PI = 3.14159265;
  void main() {
    vec2 plane = screenPoint * vec2(viewport.x / viewport.y, 1.0) * lens;
    float roll = direction.z;
    plane = mat2(cos(roll), sin(roll), -sin(roll), cos(roll)) * plane;
    vec3 ray = normalize(vec3(plane, 1.0));
    float pitch = direction.y;
    ray.yz = mat2(cos(pitch), -sin(pitch), sin(pitch), cos(pitch)) * ray.yz;
    float longitude = atan(ray.x, ray.z) + direction.x;
    longitude = mod(longitude + PI, 2.0 * PI) - PI;
    if (abs(longitude) > halfSphere) {
      gl_FragColor = vec4(0.0, 0.0, 0.0, 1.0);
      return;
    }
    vec2 uv = vec2(0.5 + longitude / (2.0 * halfSphere), 0.5 + asin(clamp(ray.y, -1.0, 1.0)) / PI);
    // In a conventional browser, preview the left eye of a stereo master.
    if (stereo == 1) uv.y = 0.5 + uv.y * 0.5;
    if (stereo == 2) uv.x *= 0.5;
    gl_FragColor = texture2D(frame, uv);
  }
`;
function renderer(canvas) {
    const gl = canvas.getContext("webgl", { alpha: false, antialias: false });
    if (!gl)
        throw new Error("WebGL is unavailable.");
    const shader = (kind, source) => {
        const result = gl.createShader(kind);
        if (!result)
            throw new Error("Unable to allocate a shader.");
        gl.shaderSource(result, source);
        gl.compileShader(result);
        if (!gl.getShaderParameter(result, gl.COMPILE_STATUS))
            throw new Error("Unable to compile a shader.");
        return result;
    };
    const program = gl.createProgram();
    const buffer = gl.createBuffer();
    const texture = gl.createTexture();
    if (!program || !buffer || !texture)
        throw new Error("Unable to allocate the panoramic renderer.");
    const vertexShader = shader(gl.VERTEX_SHADER, vertex);
    const fragmentShader = shader(gl.FRAGMENT_SHADER, fragment);
    gl.attachShader(program, vertexShader);
    gl.attachShader(program, fragmentShader);
    gl.linkProgram(program);
    gl.deleteShader(vertexShader);
    gl.deleteShader(fragmentShader);
    if (!gl.getProgramParameter(program, gl.LINK_STATUS))
        throw new Error("Unable to link the panoramic renderer.");
    gl.useProgram(program);
    gl.bindBuffer(gl.ARRAY_BUFFER, buffer);
    gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1, -1, 1, -1, -1, 1, 1, 1]), gl.STATIC_DRAW);
    const corner = gl.getAttribLocation(program, "corner");
    gl.enableVertexAttribArray(corner);
    gl.vertexAttribPointer(corner, 2, gl.FLOAT, false, 0, 0);
    gl.bindTexture(gl.TEXTURE_2D, texture);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
    gl.pixelStorei(gl.UNPACK_FLIP_Y_WEBGL, true);
    const viewport = gl.getUniformLocation(program, "viewport");
    const direction = gl.getUniformLocation(program, "direction");
    const lens = gl.getUniformLocation(program, "lens");
    const halfSphere = gl.getUniformLocation(program, "halfSphere");
    const stereo = gl.getUniformLocation(program, "stereo");
    const maxTextureSize = gl.getParameter(gl.MAX_TEXTURE_SIZE);
    return {
        upload(video) {
            if (video.videoWidth > maxTextureSize || video.videoHeight > maxTextureSize) {
                throw new Error("The video exceeds this browser’s panoramic texture limit.");
            }
            gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, video);
            if (gl.getError() !== gl.NO_ERROR)
                throw new Error("Unable to use this video as a panoramic texture.");
        },
        draw(camera, hemisphere, layout) {
            const ratio = Math.min(devicePixelRatio, 2);
            const width = Math.min(1920, Math.max(1, Math.round(canvas.clientWidth * ratio)));
            const height = Math.max(1, Math.round(width * canvas.clientHeight / Math.max(1, canvas.clientWidth)));
            if (canvas.width !== width || canvas.height !== height) {
                canvas.width = width;
                canvas.height = height;
            }
            gl.viewport(0, 0, width, height);
            gl.uniform2f(viewport, width, height);
            const radians = Math.PI / 180;
            gl.uniform3f(direction, camera.yaw * radians, camera.pitch * radians, camera.roll * radians);
            gl.uniform1f(lens, Math.tan(camera.fov * radians / 2));
            gl.uniform1f(halfSphere, hemisphere ? Math.PI / 2 : Math.PI);
            gl.uniform1i(stereo, layout);
            gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4);
        },
    };
}
const defaultCamera = { yaw: 0, pitch: 0, roll: 0, fov: 64 };
const cameraLimits = {
    yaw: [0, 360], pitch: [-90, 90], roll: [-180, 180], fov: [1, 179],
};
function readCamera(input) {
    if (!input || typeof input !== "object" || Array.isArray(input)) {
        throw new TypeError("Supply 360° camera properties.");
    }
    const result = {};
    for (const [name, value] of Object.entries(input)) {
        if (!Object.hasOwn(cameraLimits, name))
            throw new TypeError("Unknown camera property.");
        const key = name;
        const [min, max] = cameraLimits[key];
        if (typeof value !== "number" || !Number.isFinite(value) || value < min || value > max) {
            throw new RangeError(`${name} must be between ${min} and ${max} degrees.`);
        }
        result[key] = value;
    }
    return result;
}
function connectPanorama(stage) {
    const video = stage.querySelector("video");
    const canvas = stage.querySelector("canvas");
    const captions = stage.querySelector("[data-panorama-captions]");
    const buttons = stage.parentElement.querySelector("[data-panorama-controls]");
    const toggle = buttons.querySelector("[data-panorama-toggle]");
    const reset = buttons.querySelector("[data-panorama-reset]");
    const status = buttons.querySelector("[role=status]");
    const labels = {
        watchFlat: buttons.dataset.watchFlat || "Watch flat",
        explorePanorama: buttons.dataset.explorePanorama || "Explore panorama",
        unavailable: buttons.dataset.panoramaUnavailable || "Panoramic rendering is unavailable. Flat playback is available.",
    };
    const player = stage.closest(".archive-player");
    const pip = player.querySelector("[data-control=pip]");
    const mode = stage.dataset.panorama || "";
    const layout = mode.endsWith("top-bottom") ? 1 : mode.endsWith("side-by-side") ? 2 : 0;
    const hemisphere = mode.startsWith("180");
    let surface;
    let ready = false;
    let active = false;
    let camera = { ...defaultCamera };
    let frameRequest;
    let pointer;
    function draw() {
        if (active && ready)
            surface?.draw(camera, hemisphere, layout);
    }
    function showCaptions() {
        const text = [];
        for (const track of Array.from(video.textTracks)) {
            if (track.mode !== "showing")
                continue;
            for (const cue of Array.from(track.activeCues || [])) {
                if (cue instanceof VTTCue)
                    text.push(cue.getCueAsHTML().textContent || "");
            }
        }
        captions.textContent = text.join("\n");
        captions.hidden = !active || !text.length;
    }
    function update(enabled, message = "") {
        active = enabled;
        stage.dataset.active = String(enabled);
        canvas.hidden = !enabled;
        reset.disabled = !enabled;
        if (pip)
            pip.disabled = enabled;
        toggle.textContent = enabled ? labels.watchFlat : labels.explorePanorama;
        status.textContent = message;
        showCaptions();
        if (!enabled && frameRequest !== undefined) {
            video.cancelVideoFrameCallback(frameRequest);
            frameRequest = undefined;
        }
    }
    function feed() {
        if (!active || video.readyState < HTMLMediaElement.HAVE_CURRENT_DATA)
            return;
        try {
            surface?.upload(video);
            ready = true;
            draw();
        }
        catch {
            update(false, labels.unavailable);
        }
    }
    function nextFrame() {
        if (!active || frameRequest !== undefined)
            return;
        frameRequest = video.requestVideoFrameCallback(() => {
            frameRequest = undefined;
            feed();
            nextFrame();
        });
    }
    function open() {
        try {
            surface ??= renderer(canvas);
            update(true);
            feed();
            nextFrame();
        }
        catch {
            update(false, labels.unavailable);
        }
    }
    function setCamera(patch) {
        const next = { ...camera, ...patch };
        if (Object.keys(next).every(key => next[key] === camera[key]))
            return { ...camera };
        camera = next;
        draw();
        if (!hemisphere)
            video.dispatchEvent(new CustomEvent("camerachange", { detail: { ...camera } }));
        return { ...camera };
    }
    function look(dx, dy) {
        const degrees = 180 / Math.PI;
        const yaw = camera.yaw + dx * degrees;
        setCamera({
            yaw: hemisphere ? Math.max(-90, Math.min(90, yaw)) : (yaw % 360 + 360) % 360,
            pitch: Math.max(-90, Math.min(90, camera.pitch + dy * degrees)),
        });
    }
    reset.onclick = () => setCamera(defaultCamera);
    toggle.onclick = () => { if (active)
        update(false);
    else
        open(); };
    canvas.onkeydown = event => {
        const step = 0.18;
        switch (event.key) {
            case "ArrowLeft":
                look(-step, 0);
                break;
            case "ArrowRight":
                look(step, 0);
                break;
            case "ArrowUp":
                look(0, step);
                break;
            case "ArrowDown":
                look(0, -step);
                break;
            default: return;
        }
        event.preventDefault();
    };
    let x = 0;
    let y = 0;
    canvas.onpointerdown = event => {
        if (!event.isPrimary || event.button !== 0)
            return;
        pointer = event.pointerId;
        x = event.clientX;
        y = event.clientY;
        canvas.setPointerCapture(pointer);
    };
    canvas.onpointermove = event => {
        if (pointer !== event.pointerId)
            return;
        look((x - event.clientX) * 0.006, (event.clientY - y) * 0.006);
        x = event.clientX;
        y = event.clientY;
    };
    canvas.onlostpointercapture = () => { pointer = undefined; };
    if (player.dataset.context === "no")
        canvas.oncontextmenu = event => event.preventDefault();
    canvas.addEventListener("webglcontextlost", event => {
        event.preventDefault();
        ready = false;
        update(false, labels.unavailable);
    });
    canvas.addEventListener("webglcontextrestored", () => { surface = undefined; });
    new ResizeObserver(draw).observe(stage);
    for (const track of Array.from(video.textTracks))
        track.addEventListener("cuechange", showCaptions);
    video.textTracks.addEventListener("change", showCaptions);
    video.addEventListener("seeked", feed);
    video.addEventListener("loadeddata", feed);
    video.addEventListener("emptied", () => { ready = false; });
    buttons.hidden = false;
    open();
    return {
        supportsCamera: () => !hemisphere && active && !video.error,
        get: () => ({ ...camera }),
        set: (value) => setCamera(readCamera(value)),
    };
}
const stage = document.querySelector("[data-panorama]");
export const panoramaCamera = stage ? connectPanorama(stage) : undefined;
