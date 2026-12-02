"use strict";

(() => {
  const blockList = document.getElementById("blocks");
  const titleField = document.getElementById("note-title");
  const sourceLink = document.getElementById("source-link");
  const saveStatus = document.getElementById("save-status");
  const emptyHint = document.getElementById("empty-hint");
  const undoStack = [];
  const redoStack = [];
  const invalidatedBlockIds = new Set();
  const canvas = document.getElementById("annotation-canvas");
  const noteSurface = document.getElementById("note-surface");
  const chatMessages = document.getElementById("chat-messages");
  const chatInput = document.getElementById("chat-input");
  const pendingChatImages = [];
  const pendingImageRequests = new Map();
  let annotations = [];
  let strokes = [];
  let activeStroke = null;
  let activeTool = "pen";
  let drawingEnabled = false;
  let annotationSaveTimer = null;
  let chatBusy = false;
  let streamingMessage = null;
  let bridge = null;
  let spectrum = null;
  let saveTimer = null;
  let lastSnapshot = null;
  let lastHistoryAt = 0;
  let revision = 0;
  let persistedBlockIds = new Set();
  let imageRequestCounter = 0;

  function blockContentText(element) {
    return element.dataset.kind === "image" ? element.textContent : element.innerText;
  }

  function snapshot() {
    return {
      title: titleField.value,
      blocks: [...blockList.querySelectorAll(".block")].map((block) => ({
        id: block.dataset.id ? Number(block.dataset.id) : null,
        kind: block.dataset.kind,
        content: blockContentText(block.querySelector(".block-content")),
        source_url: block.dataset.sourceUrl || "",
      })),
    };
  }

  function pushUndo(state = snapshot()) {
    undoStack.push(state);
    if (undoStack.length > 100) undoStack.shift();
    redoStack.length = 0;
  }

  function updateEmptyHint() {
    emptyHint.hidden = blockList.childElementCount > 0;
  }

  function containsMarkdown(source) {
    return /^#{1,6}\s|^\s*(?:[-*+]|\d+\.)\s|\|.*\|$|```|\*\*|~~|\[[^\]]+\]\(https?:/m.test(
      source
    );
  }

  function renderBlock(blockData) {
    const block = document.createElement("article");
    block.className = "block";
    block.dataset.id = blockData.id || "";
    block.dataset.kind = blockData.kind || "text";
    block.dataset.sourceUrl = blockData.source_url || "";

    const tools = document.createElement("header");
    tools.className = "block-tools";
    const addButton = document.createElement("button");
    addButton.type = "button";
    addButton.className = "block-add";
    addButton.textContent = "+";
    addButton.title = "Add a block below";
    addButton.setAttribute("aria-label", "Add a block below");
    const handle = document.createElement("button");
    handle.type = "button";
    handle.className = "drag-handle";
    handle.setAttribute("aria-label", "Drag to move block");
    handle.title = "Drag to reorder";
    for (let dot = 0; dot < 6; dot += 1) {
      handle.append(document.createElement("span"));
    }
    const kind = document.createElement("span");
    kind.className = "block-kind";
    kind.textContent = block.dataset.kind;
    tools.append(addButton, handle, kind);

    const content = document.createElement("div");
    content.className = "block-content";
    content.contentEditable = "true";
    content.spellcheck = true;
    content.dataset.kind = block.dataset.kind;
    content.textContent = blockData.content || "";

    const preview = document.createElement("div");
    preview.className = "markdown-preview";
    preview.hidden = true;

    let remoteImageSource = "";
    if (block.dataset.kind === "image") {
      const image = document.createElement("img");
      image.className = "image-block";
      const imageSource = blockData.content || "";
      if (/^https?:\/\//i.test(imageSource)) {
        remoteImageSource = imageSource;
      } else {
        image.src = imageSource.startsWith("/")
          ? localImagePath(imageSource)
          : imageSource;
      }
      image.alt = "Image from source page";
      image.loading = "lazy";
      content.hidden = true;
      preview.hidden = false;
      preview.append(image);
      const loadMessage = document.createElement("span");
      loadMessage.className = "image-load-message";
      loadMessage.hidden = true;
      preview.append(loadMessage);
      image.addEventListener("error", () => {
        image.classList.add("image-load-failed");
        image.title = "Image could not be loaded from its source.";
      });
    }

    const menu = document.createElement("details");
    menu.className = "block-menu";
    const menuButton = document.createElement("summary");
    menuButton.textContent = "···";
    menuButton.title = "More block actions";
    menuButton.setAttribute("aria-label", "More block actions");
    const menuItems = document.createElement("div");
    menuItems.className = "block-menu-items";
    const previewButton = makeButton("Preview", "Preview this block as Markdown");
    const duplicateButton = makeButton("Duplicate", "Duplicate this block");
    const mergeButton = makeButton("Merge with next", "Merge this block with the next");
    const deleteButton = makeButton("Delete", "Delete this block");
    menuItems.append(previewButton, duplicateButton, mergeButton, deleteButton);
    menu.append(menuButton, menuItems);
    tools.append(menu);
    block.append(tools, content, preview);

    addButton.addEventListener("click", () => {
      pushUndo();
      const newBlock = renderBlock({
        kind: "text",
        content: "",
        source_url: spectrum?.source_url || "",
      });
      block.after(newBlock);
      newBlock.querySelector(".block-content").focus();
      afterStructureChange();
    });
    content.addEventListener("input", onContentInput);
    previewButton.addEventListener("click", () => {
      if (preview.hidden) {
        preview.hidden = false;
        content.hidden = true;
        previewButton.textContent = "Edit";
        renderMarkdown(blockContentText(content), (markup) => {
          if (!preview.hidden) {
            preview.innerHTML = markup;
            renderMath(preview);
          }
        });
      } else {
        content.hidden = false;
        preview.hidden = true;
        previewButton.textContent = "Preview";
      }
      menu.open = false;
    });
    duplicateButton.addEventListener("click", () => {
      pushUndo();
      const duplicate = snapshotBlock(block);
      duplicate.id = null;
      block.after(renderBlock(duplicate));
      menu.open = false;
      afterStructureChange();
    });
    mergeButton.addEventListener("click", () => {
      const next = block.nextElementSibling;
      if (!next) return;
      pushUndo();
      content.textContent = `${blockContentText(content).trimEnd()}\n${blockContentText(next.querySelector(".block-content")) || ""}`.trimStart();
      next.remove();
      menu.open = false;
      afterStructureChange();
    });
    deleteButton.addEventListener("click", () => {
      pushUndo();
      const deletedId = Number(block.dataset.id);
      if (deletedId) {
        annotations = annotations.filter(
          (annotation) => Number(annotation.block_id) !== deletedId
        );
        queueAnnotationSave();
      }
      block.remove();
      afterStructureChange();
    });

    if (
      block.dataset.kind === "text" &&
      containsMarkdown(String(blockData.content || ""))
    ) {
      preview.hidden = false;
      content.hidden = true;
      previewButton.textContent = "Edit";
      renderMarkdown(blockContentText(content), (markup) => {
        if (block.isConnected && !preview.hidden) {
          preview.innerHTML = markup;
          renderMath(preview);
        }
      });
    }

    if (remoteImageSource && bridge) {
      const requestId = `image-${++imageRequestCounter}`;
      pendingImageRequests.set(requestId, {
        block,
        image: preview.querySelector(".image-block"),
        loadMessage: preview.querySelector(".image-load-message"),
        url: remoteImageSource,
      });
      bridge.fetch_image(
        remoteImageSource,
        block.dataset.sourceUrl,
        requestId
      );
    }

    return block;
  }

  function makeButton(text, title) {
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = text;
    button.title = title;
    return button;
  }

  function snapshotBlock(block) {
    return {
      id: block.dataset.id ? Number(block.dataset.id) : null,
      kind: block.dataset.kind,
      content: blockContentText(block.querySelector(".block-content")),
      source_url: block.dataset.sourceUrl || "",
    };
  }

  function onContentInput() {
    const current = snapshot();
    const now = Date.now();
    if (now - lastHistoryAt > 500 && lastSnapshot) pushUndo(lastSnapshot);
    lastHistoryAt = now;
    lastSnapshot = current;
    applyTextHighlights();
    updateTitle();
    queueSave();
  }

  function afterStructureChange() {
    lastSnapshot = snapshot();
    updateEmptyHint();
    updateTitle();
    queueSave();
  }

  function updateTitle() {
    document.title = `${titleField.value.trim() || "Untitled Spectrum"} — Spectrum`;
  }

  function queueSave() {
    revision += 1;
    saveStatus.textContent = "Unsaved changes";
    clearTimeout(saveTimer);
    saveTimer = setTimeout(saveNow, 800);
  }

  function saveNow() {
    if (!bridge || !spectrum) return;
    const currentRevision = revision;
    const payload = snapshot();
    payload.id = spectrum.id;
    payload.source_url = spectrum.source_url;
    saveStatus.textContent = "Saving…";
    bridge.save_spectrum(JSON.stringify(payload), (encoded) => {
      if (currentRevision !== revision) return;
      if (!encoded) {
        saveStatus.textContent = "Save failed";
        return;
      }
      try {
        const saved = JSON.parse(encoded);
        spectrum.id = saved.id;
        spectrum.source_url = saved.source_url;
        const savedIds = new Set(saved.blocks.map((block) => Number(block.id)));
        for (const id of persistedBlockIds) {
          if (!savedIds.has(id)) invalidatedBlockIds.add(id);
        }
        persistedBlockIds = savedIds;
        [...blockList.querySelectorAll(".block")].forEach((block, index) => {
          block.dataset.id = saved.blocks[index]?.id || "";
        });
        lastSnapshot = snapshot();
        saveStatus.textContent = "Saved";
        const pending = annotations.some(
          (annotation) => annotation.type === "highlight" && !annotation.block_id
        );
        if (pending) saveAnnotations();
      } catch {
        saveStatus.textContent = "Save failed";
      }
    });
  }

  function renderMarkdown(source, callback) {
    if (!bridge) return;
    bridge.render_markdown(source, callback);
  }

  function renderMath(element) {
    if (typeof renderMathInElement !== "function") return;
    renderMathInElement(element, {
      delimiters: [
        { left: "$$", right: "$$", display: true },
        { left: "\\[", right: "\\]", display: true },
        { left: "\\(", right: "\\)", display: false },
        { left: "$", right: "$", display: false },
      ],
      throwOnError: false,
      ignoredTags: ["script", "noscript", "style", "textarea", "pre", "code"],
    });
  }

  function localImagePath(path) {
    return path.startsWith("/") ? new URL(`file://${path}`).href : path;
  }

  function addImageBlock(path) {
    if (!path) return;
    pushUndo();
    const block = renderBlock({
      kind: "image",
      content: path,
      source_url: spectrum?.source_url || "",
    });
    blockList.append(block);
    afterStructureChange();
  }

  function readImageFile(file, callback) {
    if (!file || !file.type.startsWith("image/")) return;
    if (file.size > 20 * 1024 * 1024) {
      showChatError("Images must be 20 MB or smaller.");
      return;
    }
    const reader = new FileReader();
    reader.onload = () => callback(String(reader.result || ""));
    reader.onerror = () => showChatError("Could not read the selected image.");
    reader.readAsDataURL(file);
  }

  function saveImageData(dataUrl, callback) {
    if (!bridge) return;
    bridge.save_image(dataUrl, (path) => {
      if (!path) return;
      callback(path);
    });
  }

  function onImageFetched(requestId, originalUrl, localPath) {
    const pending = pendingImageRequests.get(requestId);
    if (!pending || pending.url !== originalUrl || !pending.block.isConnected) return;
    pendingImageRequests.delete(requestId);
    pending.block.querySelector(".block-content").textContent = localPath;
    pending.image.src = localImagePath(localPath);
    pending.image.classList.remove("image-load-failed");
    pending.image.alt = "Image saved from source page";
    pending.loadMessage.hidden = true;
    queueSave();
  }

  function onImageFetchFailed(requestId, message) {
    const pending = pendingImageRequests.get(requestId);
    if (!pending) return;
    pendingImageRequests.delete(requestId);
    pending.image.removeAttribute("src");
    pending.image.classList.add("image-load-failed");
    pending.image.alt = "";
    pending.loadMessage.textContent = `Image could not be loaded: ${message.slice(0, 180)}`;
    pending.loadMessage.hidden = false;
  }

  function queueAnnotationSave() {
    clearTimeout(annotationSaveTimer);
    annotationSaveTimer = setTimeout(saveAnnotations, 250);
  }

  function saveAnnotations() {
    if (!bridge) return;
    const drawing = {
      type: "drawing",
      strokes,
      block_id: null,
    };
    const persisted = [
      drawing,
      ...annotations.filter((annotation) => annotation.type === "highlight"),
    ];
    bridge.save_annotations(JSON.stringify(persisted), (saved) => {
      if (!saved) saveStatus.textContent = "Annotation save failed";
    });
  }

  function configureCanvas() {
    const width = Math.max(noteSurface.scrollWidth, noteSurface.clientWidth);
    const height = Math.max(noteSurface.scrollHeight, noteSurface.clientHeight);
    const ratio = window.devicePixelRatio || 1;
    canvas.style.width = `${width}px`;
    canvas.style.height = `${height}px`;
    canvas.width = Math.round(width * ratio);
    canvas.height = Math.round(height * ratio);
    const context = canvas.getContext("2d");
    context.setTransform(ratio, 0, 0, ratio, 0, 0);
    redrawStrokes();
  }

  function redrawStrokes() {
    const context = canvas.getContext("2d");
    const width = parseFloat(canvas.style.width) || 1;
    const height = parseFloat(canvas.style.height) || 1;
    context.clearRect(0, 0, width, height);
    for (const stroke of strokes) {
      if (!stroke.points?.length) continue;
      context.save();
      context.globalCompositeOperation =
        stroke.tool === "eraser" ? "destination-out" : "source-over";
      context.strokeStyle = stroke.color;
      context.globalAlpha = stroke.tool === "highlighter" ? 0.3 : 1;
      context.lineWidth = stroke.width * (stroke.tool === "highlighter" ? 3 : 1);
      context.lineCap = "round";
      context.lineJoin = "round";
      context.beginPath();
      stroke.points.forEach((point, index) => {
        const x = point[0] * width;
        const y = point[1] * height;
        if (index === 0) context.moveTo(x, y);
        else context.lineTo(x, y);
      });
      if (stroke.points.length === 1) {
        const [x, y] = stroke.points[0];
        context.lineTo(x * width + 0.01, y * height + 0.01);
      }
      context.stroke();
      context.restore();
    }
  }

  function pointerPoint(event) {
    const bounds = canvas.getBoundingClientRect();
    return [
      Math.max(0, Math.min(1, (event.clientX - bounds.left) / bounds.width)),
      Math.max(0, Math.min(1, (event.clientY - bounds.top) / bounds.height)),
    ];
  }

  function enableDrawing(enabled) {
    drawingEnabled = enabled;
    canvas.classList.toggle("drawing", enabled);
    document.getElementById("annotation-toolbar").hidden = !enabled;
    document.getElementById("toggle-annotations").classList.toggle("active", enabled);
  }

  function rangeOffset(root, node, offset) {
    const range = document.createRange();
    range.selectNodeContents(root);
    range.setEnd(node, offset);
    return range.toString().length;
  }

  function applyChatInsertion(content, blockId) {
    const text = String(content || "").trim();
    if (!text) return;
    pushUndo();
    const match = blockId
      ? [...blockList.querySelectorAll(".block")].find(
          (block) => Number(block.dataset.id) === Number(blockId)
        )
      : null;
    if (match) {
      match.dataset.kind = "text";
      const editor = match.querySelector(".block-content");
      editor.dataset.kind = "text";
      editor.hidden = false;
      editor.textContent = text;
      match.querySelector(".block-kind").textContent = "text";
      match.querySelector(".markdown-preview").hidden = true;
      const previewButton = match.querySelector(".block-tools button");
      if (previewButton) previewButton.textContent = "Preview";
    } else {
      blockList.append(renderBlock({
        kind: "text",
        content: text,
        source_url: spectrum?.source_url || "",
      }));
    }
    afterStructureChange();
  };

  window.prismInsertChat = applyChatInsertion;
  window.prismReloadSpectrum = () => {
    if (!bridge) return;
    bridge.get_spectrum((encoded) => {
      if (!encoded) return;
      spectrum = JSON.parse(encoded);
      titleField.value = spectrum.title;
      blockList.replaceChildren(...spectrum.blocks.map(renderBlock));
      lastSnapshot = snapshot();
      updateEmptyHint();
      updateTitle();
      applyTextHighlights();
      configureCanvas();
    });
  };
  window.prismChatStarted = () => {
    chatBusy = true;
    document.getElementById("chat-send").disabled = true;
    streamingMessage = document.createElement("article");
    streamingMessage.className = "chat-message assistant";
    const body = document.createElement("div");
    body.className = "markdown-preview";
    body.textContent = "";
    streamingMessage.append(body);
    chatMessages.append(streamingMessage);
    chatMessages.scrollTop = chatMessages.scrollHeight;
  };
  window.prismChatChunk = (text) => {
    if (!streamingMessage) window.prismChatStarted();
    streamingMessage.querySelector(".markdown-preview").textContent += text;
    chatMessages.scrollTop = chatMessages.scrollHeight;
  };
  window.prismChatResetStream = () => {
    if (streamingMessage) streamingMessage.querySelector(".markdown-preview").textContent = "";
  };
  window.prismChatStep = (text) => {
    const row = document.createElement("p");
    row.className = "chat-step";
    row.textContent = text;
    chatMessages.append(row);
    chatMessages.scrollTop = chatMessages.scrollHeight;
  };
  window.prismChatFinished = (content) => {
    if (streamingMessage) streamingMessage.remove();
    streamingMessage = null;
    chatBusy = false;
    document.getElementById("chat-send").disabled = false;
    renderChatMessage({ role: "assistant", content, image_paths: [] });
  };
  window.prismChatError = (message) => {
    if (streamingMessage) streamingMessage.remove();
    streamingMessage = null;
    chatBusy = false;
    document.getElementById("chat-send").disabled = false;
    showChatError(message);
  };

  function applyTextHighlights() {
    if (!window.CSS?.highlights || !window.Highlight) return;
    const rangesByColor = new Map();
    for (const annotation of annotations) {
      if (annotation.type !== "highlight") continue;
      const block = [...blockList.querySelectorAll(".block")].find(
        (candidate) => Number(candidate.dataset.id) === Number(annotation.block_id)
      );
      const root = block?.querySelector(".block-content");
      if (!root || root.textContent.slice(annotation.start, annotation.end) !== annotation.quote) continue;
      const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
      let startNode = null, endNode = null, startOffset = 0, endOffset = 0, cursor = 0;
      while (walker.nextNode()) {
        const node = walker.currentNode;
        const nodeEnd = cursor + node.textContent.length;
        if (!startNode && annotation.start >= cursor && annotation.start <= nodeEnd) {
          startNode = node;
          startOffset = annotation.start - cursor;
        }
        if (!endNode && annotation.end >= cursor && annotation.end <= nodeEnd) {
          endNode = node;
          endOffset = annotation.end - cursor;
          break;
        }
        cursor = nodeEnd;
      }
      if (startNode && endNode) {
        const range = document.createRange();
        range.setStart(startNode, startOffset);
        range.setEnd(endNode, endOffset);
        const color = /^#[\da-f]{6}$/i.test(annotation.color)
          ? annotation.color.toLowerCase()
          : "#fff29a";
        if (!rangesByColor.has(color)) rangesByColor.set(color, []);
        rangesByColor.get(color).push(range);
      }
    }
    for (let index = 0; index < 12; index += 1) {
      CSS.highlights.delete(`spectrum-text-${index}`);
    }
    let index = 0;
    for (const [color, ranges] of rangesByColor) {
      if (index >= 12) break;
      CSS.highlights.set(`spectrum-text-${index}`, new Highlight(...ranges));
      let style = document.getElementById(`spectrum-highlight-style-${index}`);
      if (!style) {
        style = document.createElement("style");
        style.id = `spectrum-highlight-style-${index}`;
        document.head.append(style);
      }
      style.textContent =
        `::highlight(spectrum-text-${index}) { background: ${color}66; }`;
      index += 1;
    }
  }

  function showChatError(message) {
    const row = document.createElement("p");
    row.className = "chat-step chat-error";
    row.textContent = message;
    chatMessages.append(row);
    chatMessages.scrollTop = chatMessages.scrollHeight;
  }

  function renderChatMessage(message) {
    const article = document.createElement("article");
    article.className = `chat-message ${message.role}`;
    if (message.role === "assistant") {
      const body = document.createElement("div");
      body.className = "markdown-preview";
      renderMarkdown(message.content, (markup) => {
        body.innerHTML = markup;
        renderMath(body);
      });
      article.append(body);
    } else {
      const body = document.createElement("p");
      body.textContent = message.content;
      article.append(body);
    }
    for (const path of message.image_paths || []) {
      const image = document.createElement("img");
      image.src = localImagePath(path);
      image.alt = "Chat attachment";
      article.append(image);
    }
    if (message.role === "assistant" && message.content) {
      const tools = document.createElement("div");
      tools.className = "chat-message-tools";
      const target = document.createElement("select");
      target.setAttribute("aria-label", "Replace a note block");
      const empty = document.createElement("option");
      empty.value = "";
      empty.textContent = "Insert or replace…";
      target.append(empty);
      for (const [index, block] of [...blockList.querySelectorAll(".block")].entries()) {
        const option = document.createElement("option");
        option.value = block.dataset.id || "";
        option.textContent = `${index + 1}. ${block.dataset.kind}`;
        if (!option.value) option.disabled = true;
        target.append(option);
      }
      const insert = makeButton("Insert into note", "Add this reply as a note block");
      const replace = makeButton("Replace block", "Replace the selected note block");
      insert.addEventListener("click", () => {
        if (bridge) bridge.insert_into_note(message.content, "");
      });
      replace.addEventListener("click", () => {
        if (!target.value) {
          showChatError("Choose a saved note block to replace.");
          return;
        }
        if (bridge) bridge.insert_into_note(message.content, target.value);
      });
      tools.append(target, insert, replace);
      article.append(tools);
    }
    chatMessages.append(article);
    chatMessages.scrollTop = chatMessages.scrollHeight;
  }

  function updateAttachmentCount() {
    document.getElementById("chat-attachment-count").textContent =
      pendingChatImages.length ? `${pendingChatImages.length} image(s) attached` : "";
  }

  function attachChatImage(file) {
    readImageFile(file, (dataUrl) => {
      saveImageData(dataUrl, (path) => {
        pendingChatImages.push(path);
        updateAttachmentCount();
      });
    });
  }

  function applyAppearance(appearance) {
    const root = document.documentElement;
    root.dataset.theme = appearance.theme === "dark" ? "dark" : "light";
    if (appearance.accent) root.style.setProperty("--accent", appearance.accent);
  }

  function restore(state) {
    titleField.value = state.title;
    const restoredBlocks = state.blocks.map((block) => ({
      ...block,
      id: invalidatedBlockIds.has(Number(block.id)) ? null : block.id,
    }));
    blockList.replaceChildren(...restoredBlocks.map(renderBlock));
    lastSnapshot = snapshot();
    updateEmptyHint();
    updateTitle();
    queueSave();
  }

  function undo() {
    if (!undoStack.length) return;
    redoStack.push(snapshot());
    restore(undoStack.pop());
  }

  function redo() {
    if (!redoStack.length) return;
    undoStack.push(snapshot());
    restore(redoStack.pop());
  }

  document.getElementById("add-block").addEventListener("click", () => {
    pushUndo();
    const kind = document.getElementById("new-block-kind").value;
    const block = renderBlock({ kind, content: "", source_url: spectrum?.source_url || "" });
    blockList.append(block);
    block.querySelector(".block-content").focus();
    afterStructureChange();
  });
  document.getElementById("undo").addEventListener("click", undo);
  document.getElementById("redo").addEventListener("click", redo);
  titleField.addEventListener("input", onContentInput);
  document.getElementById("image-file").addEventListener("change", (event) => {
    for (const file of event.target.files || []) {
      readImageFile(file, (dataUrl) => saveImageData(dataUrl, addImageBlock));
    }
    event.target.value = "";
  });

  document.getElementById("toggle-annotations").addEventListener("click", () => {
    enableDrawing(!drawingEnabled);
  });
  document.querySelectorAll("#annotation-toolbar [data-tool]").forEach((button) => {
    button.addEventListener("click", () => {
      activeTool = button.dataset.tool;
      document.querySelectorAll("#annotation-toolbar [data-tool]").forEach((item) =>
        item.classList.toggle("active", item === button)
      );
    });
  });
  document.getElementById("highlight-selection").addEventListener("click", () => {
    const selection = window.getSelection();
    if (!selection || selection.isCollapsed || !selection.rangeCount) {
      showChatError("Select text inside a note block first.");
      return;
    }
    const range = selection.getRangeAt(0);
    const block = range.commonAncestorContainer.parentElement?.closest(".block");
    const editor = block?.querySelector(".block-content");
    if (!editor || !editor.contains(range.startContainer) || !editor.contains(range.endContainer)) {
      showChatError("Text highlights must stay within one note block.");
      return;
    }
    const start = rangeOffset(editor, range.startContainer, range.startOffset);
    const end = rangeOffset(editor, range.endContainer, range.endOffset);
    const quote = editor.textContent.slice(start, end);
    if (!quote || end <= start) return;
    const color = document.getElementById("stroke-color").value;
    const apply = () => {
      annotations.push({
        type: "highlight",
        block_id: Number(block.dataset.id),
        start,
        end,
        quote,
        color,
      });
      applyTextHighlights();
      queueAnnotationSave();
    };
    if (block.dataset.id) apply();
    else {
      saveNow();
      const waitForBlock = () => {
        if (block.dataset.id) apply();
        else setTimeout(waitForBlock, 100);
      };
      setTimeout(waitForBlock, 100);
    }
  });

  canvas.addEventListener("pointerdown", (event) => {
    if (!drawingEnabled) return;
    event.preventDefault();
    try {
      canvas.setPointerCapture(event.pointerId);
    } catch {
      // Synthetic pointer events used by assistive tools cannot be captured.
    }
    const color = document.getElementById("stroke-color").value;
    const width = Number(document.getElementById("stroke-width").value);
    activeStroke = { tool: activeTool, color, width, points: [pointerPoint(event)] };
    strokes.push(activeStroke);
    redrawStrokes();
  });
  canvas.addEventListener("pointermove", (event) => {
    if (!activeStroke) return;
    activeStroke.points.push(pointerPoint(event));
    redrawStrokes();
  });
  const finishStroke = () => {
    if (!activeStroke) return;
    activeStroke = null;
    queueAnnotationSave();
  };
  canvas.addEventListener("pointerup", finishStroke);
  canvas.addEventListener("pointercancel", finishStroke);
  window.addEventListener("resize", configureCanvas);
  new ResizeObserver(configureCanvas).observe(noteSurface);

  noteSurface.addEventListener("paste", (event) => {
    const imageItem = [...(event.clipboardData?.items || [])].find((item) =>
      item.type.startsWith("image/")
    );
    if (!imageItem) return;
    const file = imageItem.getAsFile();
    if (!file) return;
    event.preventDefault();
    readImageFile(file, (dataUrl) => saveImageData(dataUrl, addImageBlock));
  });
  noteSurface.addEventListener("dragover", (event) => {
    if (
      [...(event.dataTransfer?.items || [])].some((item) => item.type.startsWith("image/")) ||
      [...(event.dataTransfer?.types || [])].some((type) =>
        ["text/uri-list", "text/html"].includes(type)
      )
    ) {
      event.preventDefault();
    }
  });
  noteSurface.addEventListener("drop", (event) => {
    const transfer = event.dataTransfer;
    const files = [...(transfer?.files || [])].filter((file) =>
      file.type.startsWith("image/")
    );
    if (files.length) {
      event.preventDefault();
      for (const file of files) {
        readImageFile(file, (dataUrl) => saveImageData(dataUrl, addImageBlock));
      }
      return;
    }
    const html = transfer?.getData("text/html") || "";
    const parsed = new DOMParser().parseFromString(html, "text/html");
    const embeddedImage = parsed.querySelector("img[src]")?.getAttribute("src");
    const uri = (transfer?.getData("text/uri-list") || "")
      .split(/\r?\n/)
      .find((line) => line && !line.startsWith("#"));
    const candidate = embeddedImage || uri || "";
    if (!candidate) return;
    let imageUrl;
    try {
      imageUrl = new URL(candidate, document.baseURI);
    } catch {
      return;
    }
    if (
      !["http:", "https:"].includes(imageUrl.protocol) ||
      (!embeddedImage && !/\.(apng|avif|gif|jpe?g|png|svg|webp)(?:$|[?#])/i.test(imageUrl.href))
    ) return;
    event.preventDefault();
    addImageBlock(imageUrl.href);
  });

  function handleChatPaste(event) {
    const imageItem = [...(event.clipboardData?.items || [])].find((item) =>
      item.type.startsWith("image/")
    );
    const file = imageItem?.getAsFile();
    if (file) {
      event.preventDefault();
      attachChatImage(file);
    }
  }
  chatMessages.addEventListener("paste", handleChatPaste);
  chatInput.addEventListener("paste", handleChatPaste);
  chatInput.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      document.getElementById("chat-form").requestSubmit();
    }
  });
  document.getElementById("chat-form").addEventListener("submit", (event) => {
    event.preventDefault();
    const text = chatInput.value.trim();
    if ((!text && !pendingChatImages.length) || chatBusy || !bridge) return;
    const imagePaths = pendingChatImages.splice(0);
    renderChatMessage({ role: "user", content: text, image_paths: imagePaths });
    updateAttachmentCount();
    chatInput.value = "";
    chatBusy = true;
    document.getElementById("chat-send").disabled = true;
    saveNow();
    bridge.send_chat(text, JSON.stringify(imagePaths));
  });
  document.getElementById("toggle-chat").addEventListener("click", () => {
    const panel = document.getElementById("chat-panel");
    panel.classList.toggle("collapsed");
    document.querySelector(".workspace").classList.toggle(
      "chat-collapsed",
      panel.classList.contains("collapsed")
    );
    document.getElementById("toggle-chat").textContent =
      panel.classList.contains("collapsed") ? "‹" : "−";
    configureCanvas();
  });

  document.addEventListener("keydown", (event) => {
    const modifier = event.metaKey || event.ctrlKey;
    if (!modifier || !event.key.toLowerCase().match(/^[zy]$/)) return;
    if (event.key.toLowerCase() === "z" && event.shiftKey) {
      event.preventDefault();
      redo();
    } else if (event.key.toLowerCase() === "y") {
      event.preventDefault();
      redo();
    } else if (event.key.toLowerCase() === "z") {
      event.preventDefault();
      undo();
    }
  });

  if (typeof QWebChannel !== "undefined" && typeof qt !== "undefined") {
    new QWebChannel(qt.webChannelTransport, (channel) => {
      bridge = channel.objects.spectrum;
      bridge.errorOccurred.connect((message) => {
        saveStatus.textContent = "Save failed";
        saveStatus.title = message;
      });
      bridge.appearanceChanged.connect((encoded) => {
        applyAppearance(JSON.parse(encoded));
      });
      bridge.imageFetched.connect(onImageFetched);
      bridge.imageFetchFailed.connect(onImageFetchFailed);
      bridge.get_appearance((encoded) => {
        applyAppearance(JSON.parse(encoded));
      });
      bridge.get_chat_history((encoded) => {
        if (!encoded) return;
        try {
          for (const message of JSON.parse(encoded)) renderChatMessage(message);
        } catch {
          showChatError("Could not load the saved chat history.");
        }
      });
      bridge.get_annotations((encoded) => {
        if (!encoded) return;
        try {
          annotations = JSON.parse(encoded).filter(
            (annotation) => annotation.type === "highlight"
          );
          strokes = JSON.parse(encoded).find(
            (annotation) => annotation.type === "drawing"
          )?.strokes || [];
          applyTextHighlights();
          configureCanvas();
        } catch {
          showChatError("Could not load saved annotations.");
        }
      });
      bridge.get_spectrum((encoded) => {
        if (!encoded) {
          saveStatus.textContent = "Unable to load Spectrum";
          return;
        }
        spectrum = JSON.parse(encoded);
        persistedBlockIds = new Set(
          spectrum.blocks.map((block) => Number(block.id))
        );
        Sortable.create(blockList, {
          animation: 150,
          handle: ".drag-handle",
          ghostClass: "sortable-ghost",
          chosenClass: "sortable-chosen",
          onStart: () => pushUndo(),
          onEnd: afterStructureChange,
        });
        titleField.value = spectrum.title;
        sourceLink.textContent = spectrum.source_url;
        try {
          const source = new URL(spectrum.source_url);
          if (source.protocol === "http:" || source.protocol === "https:") {
            sourceLink.href = source.href;
          } else {
            sourceLink.removeAttribute("href");
          }
        } catch {
          sourceLink.removeAttribute("href");
        }
        blockList.replaceChildren(...spectrum.blocks.map(renderBlock));
        lastSnapshot = snapshot();
        updateEmptyHint();
        updateTitle();
        applyTextHighlights();
        configureCanvas();
        saveStatus.textContent = "Saved";
      });
    });
  }
})();
