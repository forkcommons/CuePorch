import { renderCommentText } from "./review_comment_text.js";
const section = document.querySelector("#teamComments");
const player = document.querySelector("video");
const form = document.querySelector("#teamCommentForm");
const threads = document.querySelector("#teamCommentThreads");
const status = document.querySelector("#teamCommentsStatus");
const body = document.querySelector("#teamCommentBody");
const reply = document.querySelector("#teamCommentReply");
const cancel = document.querySelector("#teamCommentCancel");
const submit = form.querySelector("button[type=submit]");
const endpoint = section.dataset.comments;
let parent = null;
function resetReply() {
    parent = null;
    cancel.hidden = reply.hidden = true;
    reply.textContent = "";
    submit.textContent = "Post comment";
}
function renderComment(comment) {
    const item = document.createElement("li");
    const author = document.createElement("strong");
    const text = document.createElement("p");
    author.textContent = comment.author;
    renderCommentText(text, comment.body);
    item.append(author, text);
    return item;
}
function render(comments) {
    threads.replaceChildren();
    const replies = new Map();
    for (const comment of comments.filter(entry => entry.parent === null)) {
        const item = renderComment(comment);
        const seek = document.createElement("button");
        seek.type = "button";
        const seconds = Math.floor(comment.seconds);
        seek.textContent = Math.floor(seconds / 60) + ":" + String(seconds % 60).padStart(2, "0");
        seek.onclick = () => { player.currentTime = comment.seconds; };
        const respond = document.createElement("button");
        respond.type = "button";
        respond.textContent = "Reply";
        respond.onclick = () => {
            parent = comment.id;
            reply.textContent = `Replying to ${comment.author}`;
            cancel.hidden = reply.hidden = false;
            submit.textContent = "Post reply";
            body.focus();
        };
        const list = document.createElement("ol");
        replies.set(comment.id, list);
        item.prepend(seek, " ");
        item.append(respond, list);
        threads.append(item);
    }
    for (const comment of comments) {
        if (comment.parent)
            replies.get(comment.parent)?.append(renderComment(comment));
    }
}
function authorized(response) {
    if ([401, 403, 404, 409].includes(response.status)) {
        threads.replaceChildren();
        form.hidden = true;
        status.textContent = response.status === 409
            ? "Reload the video to see comments on the current version."
            : "Team comments are unavailable.";
        return false;
    }
    if (!response.ok)
        throw new Error();
    return true;
}
async function load() {
    try {
        const response = await fetch(endpoint);
        if (!authorized(response))
            return;
        const { comments } = await response.json();
        render(comments);
        status.textContent = comments.length ? "" : "No team comments yet.";
        form.hidden = false;
    }
    catch {
        status.textContent = "Unable to load team comments. Reload to try again.";
    }
}
cancel.onclick = resetReply;
form.onsubmit = async (event) => {
    event.preventDefault();
    submit.disabled = true;
    try {
        const response = await fetch(endpoint, {
            method: "POST",
            headers: { "Content-Type": "application/json", "X-CuePorch-Team": "1" },
            body: JSON.stringify({ body: body.value, parent, seconds: player.currentTime }),
        });
        if (!authorized(response))
            return;
        body.value = "";
        resetReply();
        await load();
    }
    catch {
        status.textContent = "Unable to post this comment. Check the comment and try again.";
    }
    finally {
        submit.disabled = false;
    }
};
void load();
