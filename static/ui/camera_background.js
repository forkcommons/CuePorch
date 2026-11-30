const assets = new URL("../vendor/selfie-segmentation/", import.meta.url);
let loading;
function loadModel() {
    loading ??= new Promise((resolve, reject) => {
        const script = document.createElement("script");
        script.src = new URL("selfie_segmentation.js", assets).href;
        script.onload = () => {
            const engine = window.SelfieSegmentation;
            if (engine)
                resolve(engine);
            else
                reject(new Error("The camera background model did not load."));
        };
        script.onerror = () => reject(new Error("The camera background model is unavailable."));
        document.head.append(script);
    });
    return loading;
}
export class CameraBackground {
    choice;
    picker;
    status;
    changed;
    source = null;
    model;
    pending = false;
    closed = false;
    failed = false;
    painted = false;
    lastFrame = -Infinity;
    portrait = document.createElement("canvas");
    softened = document.createElement("canvas");
    output = document.createElement("canvas");
    image;
    imageRequest = 0;
    constructor(choice, picker, status, changed) {
        this.choice = choice;
        this.picker = picker;
        this.status = status;
        this.changed = changed;
        choice.onchange = () => {
            picker.hidden = this.effect !== "image";
            this.reset(this.source);
        };
        picker.onchange = () => void this.readImage();
    }
    get effect() { return this.choice.value; }
    get transparent() { return this.effect === "transparent"; }
    ready(source) {
        return !source || this.effect === "off" || this.painted;
    }
    reset(source) {
        this.source = source;
        this.painted = false;
        this.failed = false;
        this.output.width = this.output.width;
        this.status.textContent = !source || this.effect === "off" ? ""
            : this.effect === "image" && !this.image ? "Choose a background image."
                : "Preparing the camera effect…";
        this.changed();
    }
    async readImage() {
        const request = ++this.imageRequest;
        const file = this.picker.files?.[0];
        this.image?.close();
        this.image = undefined;
        this.reset(this.source);
        if (!file)
            return;
        try {
            if (!["image/png", "image/jpeg", "image/webp"].includes(file.type) || file.size > 20 * 1024 * 1024) {
                throw new Error("Choose a PNG, JPEG, or WebP image up to 20 MB.");
            }
            const image = await createImageBitmap(file);
            if (request !== this.imageRequest || this.closed) {
                image.close();
                return;
            }
            this.image = image;
            this.reset(this.source);
        }
        catch (error) {
            if (request === this.imageRequest && this.effect === "image") {
                this.status.textContent = error instanceof Error ? error.message : "The background image could not be opened.";
            }
        }
    }
    frame(source, now) {
        if (source !== this.source)
            this.reset(source);
        if (!source || this.effect === "off")
            return source;
        if (!this.closed && !this.failed && !this.pending && now - this.lastFrame >= 65 &&
            source.readyState >= HTMLMediaElement.HAVE_CURRENT_DATA && (this.effect !== "image" || this.image)) {
            this.lastFrame = now;
            void this.segment(source);
        }
        return this.output;
    }
    async segment(source) {
        this.pending = true;
        const effect = this.effect;
        const image = this.image;
        const current = () => !this.closed && this.source === source && this.effect === effect && this.image === image;
        try {
            if (!this.model) {
                const Engine = await loadModel();
                if (this.closed)
                    return;
                this.model = new Engine({ locateFile: name => new URL(name, assets).href });
                this.model.setOptions({ modelSelection: 0 });
            }
            if (!current())
                return;
            this.model.onResults(({ image: frame, segmentationMask }) => {
                if (!current())
                    return;
                this.paint(frame, segmentationMask, effect, image);
                if (!this.painted) {
                    this.painted = true;
                    this.status.textContent = "Camera effect ready.";
                    this.changed();
                }
            });
            await this.model.send({ image: source });
        }
        catch {
            if (current()) {
                this.reset(source);
                this.failed = true;
                this.status.textContent = "Camera effects are unavailable. Choose Off to use your camera directly.";
            }
        }
        finally {
            this.pending = false;
            if (this.closed)
                void this.model?.close().catch(() => { });
        }
    }
    paint(frame, mask, effect, image) {
        const { width, height } = frame;
        if (width !== this.output.width || height !== this.output.height) {
            this.output.width = this.portrait.width = width;
            this.output.height = this.portrait.height = height;
        }
        const subject = this.portrait.getContext("2d");
        subject.globalCompositeOperation = "copy";
        subject.drawImage(mask, 0, 0, width, height);
        subject.globalCompositeOperation = "source-in";
        subject.drawImage(frame, 0, 0, width, height);
        const output = this.output.getContext("2d");
        output.clearRect(0, 0, width, height);
        if (effect === "image" && image) {
            const scale = Math.max(width / image.width, height / image.height);
            const w = image.width * scale, h = image.height * scale;
            output.drawImage(image, (width - w) / 2, (height - h) / 2, w, h);
        }
        else if (effect === "blur") {
            const smallWidth = Math.max(1, Math.round(width / 8));
            const smallHeight = Math.max(1, Math.round(height / 8));
            const radius = Math.max(2, Math.round(Math.min(smallWidth, smallHeight) * .045));
            const margin = radius * 2;
            this.softened.width = smallWidth;
            this.softened.height = smallHeight;
            const blur = this.softened.getContext("2d");
            if (typeof blur.filter === "string") {
                blur.filter = `blur(${radius}px)`;
                blur.drawImage(frame, -margin, -margin, smallWidth + 2 * margin, smallHeight + 2 * margin);
            }
            else {
                this.softened.width = Math.max(1, Math.round(smallWidth / 3));
                this.softened.height = Math.max(1, Math.round(smallHeight / 3));
                blur.imageSmoothingQuality = "high";
                blur.drawImage(frame, 0, 0, this.softened.width, this.softened.height);
            }
            output.drawImage(this.softened, 0, 0, width, height);
        }
        output.drawImage(this.portrait, 0, 0);
    }
    close() {
        this.closed = true;
        this.image?.close();
        if (!this.pending)
            void this.model?.close().catch(() => { });
    }
}
