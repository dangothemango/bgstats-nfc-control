(function () {
  "use strict";

  // 1. Live Shelf Mode countdown timers ([data-expires-at])
  function updateCountdowns() {
    var nowSec = Math.floor(Date.now() / 1000);
    var nodes = document.querySelectorAll("[data-expires-at]");
    nodes.forEach(function (node) {
      var expiresAt = parseInt(node.getAttribute("data-expires-at"), 10);
      if (!expiresAt) return;
      var remaining = expiresAt - nowSec;
      if (remaining <= 0) {
        node.textContent = "Expired";
        return;
      }
      var mins = Math.floor(remaining / 60);
      var secs = remaining % 60;
      node.textContent = mins + ":" + (secs < 10 ? "0" : "") + secs + " left";
    });
  }

  if (document.querySelector("[data-expires-at]")) {
    updateCountdowns();
    setInterval(updateCountdowns, 1000);
  }

  // 2. Tab switching on /register/{tag_id}
  var tabButtons = document.querySelectorAll("[data-tab-target]");
  if (tabButtons.length > 0) {
    tabButtons.forEach(function (btn) {
      btn.addEventListener("click", function () {
        var target = btn.getAttribute("data-tab-target");
        tabButtons.forEach(function (b) {
          b.classList.toggle("active", b === btn);
        });
        document.querySelectorAll("[data-tab-panel]").forEach(function (panel) {
          panel.classList.toggle(
            "active",
            panel.getAttribute("data-tab-panel") === target
          );
        });
      });
    });
  }

  // 3. Manual tag tap form on /debug
  var manualForm = document.getElementById("manual-tap-form");
  if (manualForm) {
    manualForm.addEventListener("submit", function (evt) {
      evt.preventDefault();
      var input = document.getElementById("manual-tag-input");
      if (!input) return;
      var raw = (input.value || "").trim();
      if (!raw) return;
      // Allow pasting either a bare tag ID or a full URL like https://nfc.dangorman.io/t/abc12345
      var parts = raw.split("/t/");
      var tagId = parts.length > 1 ? parts[parts.length - 1] : raw;
      tagId = tagId.replace(/^\/+|\/+$/g, "").split(/[?#]/)[0];
      if (!tagId) return;
      window.location.href = "/t/" + encodeURIComponent(tagId);
    });
  }

  // 4. Copy Next URL stepper on /admin/provision
  var stepperDataEl = document.getElementById("unregistered-urls-json");
  if (stepperDataEl) {
    var urls = [];
    try {
      urls = JSON.parse(stepperDataEl.textContent || "[]");
    } catch (_err) {
      urls = [];
    }
    var idx = 0;
    var completedCount = 0;
    var copySeq = 0;
    var copyLabelTimer = null;
    var display = document.getElementById("stepper-current-url");
    var statusEl = document.getElementById("stepper-status");
    var counter = document.getElementById("stepper-counter");
    var copyBtn = document.getElementById("stepper-copy-btn");
    var doneBtn = document.getElementById("stepper-done-btn");
    var nextBtn = document.getElementById("stepper-next-btn");
    var testLink = document.getElementById("stepper-test-link");

    function copyCurrentUrl(isAuto) {
      if (urls.length === 0) return;
      var currentUrl = urls[idx];
      if (!navigator.clipboard || !navigator.clipboard.writeText) {
        if (statusEl) {
          statusEl.textContent = isAuto ? "" : "Clipboard unavailable — copy the URL above.";
        }
        return;
      }
      copySeq += 1;
      var seq = copySeq;
      navigator.clipboard.writeText(currentUrl).then(
        function () {
          if (seq !== copySeq) return;
          if (statusEl) {
            statusEl.textContent = isAuto ? "Auto-copied to clipboard." : "Copied to clipboard.";
          }
          if (!isAuto && copyBtn) {
            if (copyLabelTimer) clearTimeout(copyLabelTimer);
            copyBtn.textContent = "Copied!";
            copyLabelTimer = setTimeout(function () {
              copyBtn.textContent = "Copy";
            }, 900);
          }
        },
        function () {
          if (seq !== copySeq) return;
          if (statusEl) {
            statusEl.textContent = "Tap Copy to copy this URL.";
          }
        }
      );
    }

    function renderStepper() {
      if (!display || !counter) return;
      if (urls.length === 0) {
        display.textContent =
          completedCount > 0
            ? "All tags in this queue are done!"
            : "No unregistered tags in this view.";
        counter.textContent = "0 / 0";
        if (copyBtn) copyBtn.disabled = true;
        if (doneBtn) doneBtn.disabled = true;
        if (nextBtn) nextBtn.disabled = true;
        if (testLink) testLink.style.display = "none";
        if (statusEl) {
          statusEl.textContent =
            completedCount > 0
              ? "Completed " + completedCount + " tag" + (completedCount === 1 ? "" : "s") + "."
              : "";
        }
        return;
      }
      var currentUrl = urls[idx];
      display.textContent = currentUrl;
      counter.textContent = idx + 1 + " / " + urls.length;
      if (copyBtn) copyBtn.disabled = false;
      if (doneBtn) doneBtn.disabled = false;
      if (nextBtn) nextBtn.disabled = false;
      if (testLink) {
        var parts = currentUrl.split("/t/");
        testLink.href = "/t/" + encodeURIComponent(parts[parts.length - 1]);
        testLink.style.display = "inline-flex";
      }
    }

    if (copyBtn) {
      copyBtn.addEventListener("click", function () {
        copyCurrentUrl(false);
      });
    }

    if (doneBtn) {
      doneBtn.addEventListener("click", function () {
        if (urls.length === 0) return;
        urls.splice(idx, 1);
        completedCount += 1;
        if (idx >= urls.length) idx = 0;
        renderStepper();
        if (urls.length > 0) {
          copyCurrentUrl(true);
        }
      });
    }

    if (nextBtn) {
      nextBtn.addEventListener("click", function () {
        if (urls.length === 0) return;
        idx = (idx + 1) % urls.length;
        renderStepper();
        copyCurrentUrl(true);
      });
    }

    renderStepper();
    if (urls.length > 0) {
      copyCurrentUrl(true);
    }
  }

  // 5. Live game search on /
  var gameSearchInput = document.getElementById("game-search-input");
  if (gameSearchInput) {
    var gameItems = Array.prototype.slice.call(
      document.querySelectorAll(".game-list-item")
    );
    var gamesCountEl = document.getElementById("games-count");
    var emptySearchEl = document.getElementById("games-empty-search");

    if ((gameSearchInput.defaultValue || "").trim() === "") {
      var applyClientGameFilter = function () {
        var query = (gameSearchInput.value || "").trim().toLowerCase();
        var visible = 0;
        gameItems.forEach(function (item) {
          var haystack = (item.getAttribute("data-search-text") || "").toLowerCase();
          var matches = !query || haystack.indexOf(query) !== -1;
          item.style.display = matches ? "" : "none";
          if (matches) visible += 1;
        });
        if (gamesCountEl) {
          var totalCount = gamesCountEl.getAttribute("data-total-count") || String(gameItems.length);
          var hasShelfFilter = gamesCountEl.getAttribute("data-has-shelf-filter") === "true";
          gamesCountEl.textContent =
            query || hasShelfFilter ? visible + " / " + totalCount : String(visible);
        }
        if (emptySearchEl) {
          emptySearchEl.style.display = visible === 0 && gameItems.length > 0 ? "" : "none";
        }
      };

      gameSearchInput.addEventListener("input", applyClientGameFilter);
      gameSearchInput.addEventListener("search", applyClientGameFilter);
    } else {
      var clearLink = document.getElementById("game-search-clear");
      gameSearchInput.addEventListener("search", function () {
        if ((gameSearchInput.value || "").trim() === "" && clearLink) {
          window.location.href = clearLink.getAttribute("href") || "/";
        }
      });
    }
  }

  // 6. Game name autocomplete on /register/{tag_id}
  var regGameNameInput = document.getElementById("game-name");
  var regSuggestionsEl = document.getElementById("game-name-suggestions");
  if (regGameNameInput && regSuggestionsEl) {
    var regBggIdInput = document.getElementById("game-bgg-id");
    var regStatusEl = document.getElementById("game-name-status");
    var regExistingGameSelect = document.getElementById("existing-game-id");
    var autocompleteWrap = regGameNameInput.closest(".autocomplete-wrap");
    var debounceTimer = null;
    var activeController = null;
    var requestSeq = 0;
    var currentItems = [];
    var activeIndex = -1;

    var setStatus = function (msg) {
      if (!regStatusEl) return;
      if (!msg) {
        regStatusEl.textContent = "";
        regStatusEl.hidden = true;
      } else {
        regStatusEl.textContent = msg;
        regStatusEl.hidden = false;
      }
    };

    var closeMenu = function () {
      regSuggestionsEl.hidden = true;
      regSuggestionsEl.textContent = "";
      regGameNameInput.setAttribute("aria-expanded", "false");
      currentItems = [];
      activeIndex = -1;
    };

    var highlightOption = function (nextIndex) {
      var options = regSuggestionsEl.querySelectorAll(".autocomplete-item");
      if (options.length === 0) {
        activeIndex = -1;
        return;
      }
      if (nextIndex < 0) nextIndex = options.length - 1;
      if (nextIndex >= options.length) nextIndex = 0;
      activeIndex = nextIndex;
      options.forEach(function (opt, i) {
        var isActive = i === activeIndex;
        opt.classList.toggle("active", isActive);
        opt.setAttribute("aria-selected", isActive ? "true" : "false");
      });
    };

    var selectItem = function (item) {
      regGameNameInput.value = item.name;
      if (regBggIdInput) {
        regBggIdInput.value = item.bgg_id != null ? String(item.bgg_id) : "";
      }
      if (regExistingGameSelect) {
        if (item.game_id && item.has_tag === false) {
          regExistingGameSelect.value = item.game_id;
        } else {
          regExistingGameSelect.value = "";
        }
      }
      closeMenu();
      if (regExistingGameSelect && item.game_id && item.has_tag === false) {
        setStatus(
          "Linked to tagless game " + item.name + " — tap Save Game Tag to connect."
        );
      } else {
        setStatus(
          item.bgg_id != null
            ? "Selected " + item.name + " (BGG #" + item.bgg_id + ")"
            : "Selected " + item.name
        );
      }
    };

    var renderSuggestions = function (items) {
      regSuggestionsEl.textContent = "";
      currentItems = items;
      activeIndex = -1;
      if (!items || items.length === 0) {
        closeMenu();
        return;
      }
      items.forEach(function (item) {
        var btn = document.createElement("button");
        btn.type = "button";
        btn.className = "autocomplete-item";
        btn.setAttribute("role", "option");
        btn.setAttribute("aria-selected", "false");

        var title = document.createElement("span");
        title.className = "autocomplete-item-title";
        title.textContent = item.name;
        btn.appendChild(title);

        var metaParts = [];
        if (item.year_published) metaParts.push(String(item.year_published));
        if (item.bgg_id != null) metaParts.push("BGG #" + item.bgg_id);
        if (item.source === "library" && item.has_tag === false) {
          metaParts.push("No NFC Tag · In Library");
        } else if (item.source === "library") {
          metaParts.push("In Library");
        }

        if (metaParts.length > 0) {
          var meta = document.createElement("span");
          meta.className = "autocomplete-item-meta";
          meta.textContent = metaParts.join(" · ");
          btn.appendChild(meta);
        }

        btn.addEventListener("click", function () {
          selectItem(item);
        });
        regSuggestionsEl.appendChild(btn);
      });
      regSuggestionsEl.hidden = false;
      regGameNameInput.setAttribute("aria-expanded", "true");
    };

    var runSearch = function (query) {
      requestSeq += 1;
      var seq = requestSeq;
      if (activeController && typeof activeController.abort === "function") {
        activeController.abort();
      }
      activeController = typeof AbortController !== "undefined" ? new AbortController() : null;
      setStatus("Searching games...");

      var fetchOpts = { credentials: "same-origin" };
      if (activeController) {
        fetchOpts.signal = activeController.signal;
      }

      fetch("/api/bgg/search?q=" + encodeURIComponent(query) + "&limit=8", fetchOpts)
        .then(function (resp) {
          if (!resp.ok) throw new Error("HTTP " + resp.status);
          return resp.json();
        })
        .then(function (data) {
          if (seq !== requestSeq) return;
          var results = Array.isArray(data.results) ? data.results : [];
          renderSuggestions(results);
          if (results.length === 0) {
            setStatus(
              data.warning || "No matching games found — you can still type any name."
            );
          } else {
            setStatus(data.warning || "");
          }
        })
        .catch(function (err) {
          if (err && err.name === "AbortError") return;
          if (seq !== requestSeq) return;
          closeMenu();
          setStatus("Could not load suggestions — you can still type any name.");
        });
    };

    regGameNameInput.addEventListener("input", function () {
      if (regExistingGameSelect) {
        regExistingGameSelect.value = "";
      }
      var query = (regGameNameInput.value || "").trim();
      if (debounceTimer) clearTimeout(debounceTimer);
      if (query.length < 2) {
        if (activeController && typeof activeController.abort === "function") {
          activeController.abort();
        }
        requestSeq += 1;
        closeMenu();
        setStatus("");
        return;
      }
      debounceTimer = setTimeout(function () {
        runSearch(query);
      }, 300);
    });

    regGameNameInput.addEventListener("keydown", function (evt) {
      if (regSuggestionsEl.hidden || currentItems.length === 0) return;
      if (evt.key === "ArrowDown") {
        evt.preventDefault();
        highlightOption(activeIndex + 1);
      } else if (evt.key === "ArrowUp") {
        evt.preventDefault();
        highlightOption(activeIndex - 1);
      } else if (evt.key === "Enter" && activeIndex >= 0 && currentItems[activeIndex]) {
        evt.preventDefault();
        selectItem(currentItems[activeIndex]);
      } else if (evt.key === "Escape") {
        evt.preventDefault();
        closeMenu();
      }
    });

    document.addEventListener("click", function (evt) {
      if (!autocompleteWrap) return;
      if (!autocompleteWrap.contains(evt.target)) {
        closeMenu();
      }
    });
  }

  // 7. Hide cover art background cleanly if image fails to load
  var coverBgImg = document.querySelector(".cover-bg-image");
  if (coverBgImg) {
    coverBgImg.addEventListener("error", function () {
      var layer = document.querySelector(".cover-bg-layer");
      if (layer) layer.style.display = "none";
      document.body.classList.remove("has-cover-bg");
    });
  }

  // 8. Confirm destructive form actions ([data-confirm])
  document.querySelectorAll("form[data-confirm]").forEach(function (formEl) {
    formEl.addEventListener("submit", function (evt) {
      var msg = formEl.getAttribute("data-confirm");
      if (msg && !window.confirm(msg)) {
        evt.preventDefault();
      }
    });
  });
})();
