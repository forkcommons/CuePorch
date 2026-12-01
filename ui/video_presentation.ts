interface PublicVideo { id: string; title: string; }
type VideoSource = "my" | "likes" | "showcase";
interface TimedCard { start: number; title: string; text: string; link: string; image: string | null; }
interface EndScreen {
  mode: string; title?: string; text?: string; label?: string; link?: string; image?: string | null;
  videos?: string[]; source?: VideoSource; showcase?: string;
}
interface Settings { cards: TimedCard[]; ending: EndScreen; }
interface Presentation {
  version: string; settings: Settings; public_videos: PublicVideo[];
  more_sources: {
    my_videos: PublicVideo[] | null; liked_videos: PublicVideo[]; likes_signed_in: boolean;
    showcases: {id: string; title: string; videos: PublicVideo[]}[];
  };
}
type VideoRequest = <T>(suffix: string, method?: string, body?: object) => Promise<T>;

export function setupPresentation(
  call: VideoRequest,
  addPicture: (file: File) => Promise<string>,
  timestamp: (value: string) => number,
  displayTime: (seconds: number) => string,
  preview: HTMLVideoElement,
) {
  const form = document.querySelector<HTMLFormElement>("#presentationEditor")!;
  const status = document.querySelector<HTMLElement>("#presentationStatus")!;
  const rows = document.querySelector<HTMLOListElement>("#cardRows")!;
  const add = document.querySelector<HTMLButtonElement>("#addTimedCard")!;
  const save = document.querySelector<HTMLButtonElement>("#savePresentation")!;
  const end = document.querySelector<HTMLFieldSetElement>("#ending")!;
  const videos = document.querySelector<HTMLElement>("#endVideos")!;
  const hint = document.querySelector<HTMLElement>("#endVideoHint")!;
  const signIn = document.querySelector<HTMLElement>("#endLikesSignIn")!;
  const source = end.querySelector<HTMLSelectElement>("[name=video_source]")!;
  const showcaseField = document.querySelector<HTMLElement>("#endShowcaseField")!;
  const showcase = showcaseField.querySelector<HTMLSelectElement>("select")!;
  const template = document.querySelector<HTMLTemplateElement>("#cardRow")!;
  const mode = end.querySelector<HTMLSelectElement>("[name=mode]")!;
  const field = (node: Element, name: string) => node.querySelector<HTMLInputElement | HTMLTextAreaElement>(`[name="${name}"]`)!;
  let current: Presentation;
  let changedSource = false;

  function manageImage(node: HTMLElement, digest?: string | null) {
    const image = node.querySelector<HTMLInputElement>("[name=image]")!;
    const caption = node.querySelector<HTMLElement>("[data-image-state]")!;
    image.dataset.digest = digest || "";
    caption.textContent = digest ? "Image saved" : "";
    node.querySelector<HTMLButtonElement>("[data-remove-image]")!.onclick = () => {
      image.value = "";
      image.dataset.digest = "";
      caption.textContent = "";
    };
  }

  async function savedImage(node: Element) {
    const input = node.querySelector<HTMLInputElement>("[name=image]")!;
    const file = input.files?.[0];
    if (file) {
      input.dataset.digest = await addPicture(file);
      input.value = "";
      node.querySelector<HTMLElement>("[data-image-state]")!.textContent = "Image saved";
    }
    return input.dataset.digest || null;
  }

  function appendCard(card: TimedCard) {
    const row = template.content.firstElementChild!.cloneNode(true) as HTMLLIElement;
    field(row, "start").value = displayTime(card.start);
    field(row, "title").value = card.title;
    field(row, "text").value = card.text;
    field(row, "link").value = card.link;
    manageImage(row, card.image);
    row.querySelector<HTMLButtonElement>("[data-remove-card]")!.onclick = () => {
      row.remove();
      add.disabled = false;
    };
    rows.append(row);
    add.disabled = rows.children.length >= 100;
    return row;
  }

  function visibleEndControls() {
    for (const item of end.querySelectorAll<HTMLElement>("[data-mode]")) {
      item.hidden = !item.dataset.mode!.split(" ").includes(mode.value);
      for (const input of item.querySelectorAll<HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement>("input,textarea,select")) {
        input.disabled = item.hidden;
      }
    }
    updateVideoLimit();
  }

  function updateVideoLimit() {
    const full = videos.querySelectorAll(":checked").length >= 3;
    for (const input of videos.querySelectorAll<HTMLInputElement>("input")) {
      input.disabled = mode.value !== "more" || (full && !input.checked);
    }
  }

  function legacySelection() {
    const ending = current.settings.ending;
    return !changedSource && ending.mode === "more" && !ending.source && source.value === "my";
  }

  function renderSource() {
    const sources = current.more_sources;
    const ending = current.settings.ending;
    videos.replaceChildren();
    showcaseField.hidden = source.value !== "showcase";
    signIn.hidden = source.value !== "likes" || sources.likes_signed_in;
    if (source.value === "showcase") {
      const entries = sources.showcases.find(entry => entry.id === showcase.value)?.videos ?? [];
      hint.textContent = entries.length ? "The first three eligible public videos in showcase order will appear."
        : "Choose a public showcase with eligible videos.";
      if (entries.length) {
        const list = document.createElement("ul");
        for (const entry of entries) {
          const item = document.createElement("li");
          item.textContent = entry.title;
          list.append(item);
        }
        videos.append(list);
      }
      return;
    }
    const selected = (ending.source ?? "my") === source.value ? ending.videos ?? [] : [];
    let options = source.value === "likes" ? sources.liked_videos
      : legacySelection() ? current.public_videos : sources.my_videos ?? current.public_videos;
    if (source.value === "likes") {
      options = [...options, ...current.public_videos.filter(video =>
        selected.includes(video.id) && !options.some(entry => entry.id === video.id))];
    }
    hint.textContent = options.length ? "Choose up to three public videos."
      : signIn.hidden ? "This source has no eligible public videos." : "";
    for (const video of options) {
      const label = document.createElement("label");
      const input = document.createElement("input");
      input.type = "checkbox";
      input.name = "videos";
      input.value = video.id;
      input.checked = selected.includes(video.id);
      label.append(input, " " + video.title);
      videos.append(label);
    }
    videos.onchange = updateVideoLimit;
    updateVideoLimit();
  }

  function render(value: Presentation) {
    current = value;
    rows.replaceChildren();
    add.disabled = false;
    current.settings.cards.forEach(appendCard);
    const ending = current.settings.ending;
    mode.value = ending.mode;
    changedSource = false;
    source.value = ending.source ?? "my";
    showcase.replaceChildren(new Option("Choose a showcase", ""),
      ...current.more_sources.showcases.map(entry => new Option(entry.title, entry.id)));
    showcase.value = ending.showcase ?? "";
    for (const key of ["title", "text", "label", "link"] as const) field(end, key).value = ending[key] || "";
    manageImage(end, ending.image);
    visibleEndControls();
    renderSource();
  }

  mode.onchange = visibleEndControls;
  source.onchange = () => {
    changedSource = true;
    renderSource();
  };
  showcase.onchange = renderSource;
  add.onclick = () => {
    const row = appendCard({start: Math.floor(preview.currentTime || 0), title: "", text: "", link: "", image: null});
    field(row, "title").focus();
  };
  form.onsubmit = async (event) => {
    event.preventDefault();
    save.disabled = true;
    status.textContent = "";
    try {
      const cards = [];
      for (const row of rows.children) {
        cards.push({start: timestamp(field(row, "start").value), title: field(row, "title").value,
          text: field(row, "text").value, link: field(row, "link").value, image: await savedImage(row)});
      }
      const ending: EndScreen = {mode: mode.value};
      for (const key of ["title", "text", "label", "link"] as const) ending[key] = field(end, key).value;
      if (!end.querySelector<HTMLInputElement>("[name=image]")!.disabled) ending.image = await savedImage(end);
      if (ending.mode === "more") {
        if (!legacySelection()) ending.source = source.value as VideoSource;
        if (ending.source === "showcase") ending.showcase = showcase.value;
        else ending.videos = Array.from(videos.querySelectorAll<HTMLInputElement>(":checked"), (input) => input.value);
      }
      render(await call<Presentation>("/presentation", "PUT", {
        version: current.version, previous: current.settings, cards, ending,
      }));
      status.textContent = "Cards and end screen saved.";
    } catch (error) {
      status.textContent = error instanceof Error ? error.message : String(error);
    } finally {
      save.disabled = false;
    }
  };

  return async () => {
    form.hidden = true;
    try {
      render(await call<Presentation>("/presentation"));
      form.hidden = false;
    } catch (error) {
      status.textContent = error instanceof Error ? error.message : String(error);
      form.hidden = false;
      save.disabled = true;
      add.disabled = true;
    }
  };
}
