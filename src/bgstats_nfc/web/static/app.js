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
      // Allow pasting either a bare tag ID or a full URL like https://nfc.example.com/t/abc12345
      var parts = raw.split("/t/");
      var tagId = parts.length > 1 ? parts[parts.length - 1] : raw;
      tagId = tagId.replace(/^\/+|\/+$/g, "").split(/[?#]/)[0];
      if (!tagId) return;
      window.location.href = "/t/" + encodeURIComponent(tagId);
    });
  }

  // 4. Generate & Copy tag URL on /admin/provision
  var provisionForm = document.getElementById("provision-form");
  var generatedTagBox = document.getElementById("generated-tag-box");
  if (provisionForm && generatedTagBox) {
    var generateBtn = document.getElementById("generate-tag-btn");
    var generatedUrlDisplay = document.getElementById("generated-url-display");
    var generatedStatusEl = document.getElementById("generated-url-status");
    var copyGeneratedBtn = document.getElementById("copy-generated-url-btn");
    var openGeneratedLink = document.getElementById("open-generated-tag-link");
    var copyLabelTimer = null;

    var copyTextWithFeedback = function (text, buttonEl, defaultLabel) {
      if (!text) return;
      if (!navigator.clipboard || !navigator.clipboard.writeText) {
        if (generatedStatusEl) {
          generatedStatusEl.textContent = "Clipboard unavailable — copy the URL above.";
        }
        return;
      }
      navigator.clipboard.writeText(text).then(
        function () {
          if (generatedStatusEl) generatedStatusEl.textContent = "Copied to clipboard.";
          if (buttonEl) {
            if (copyLabelTimer) clearTimeout(copyLabelTimer);
            buttonEl.textContent = "Copied!";
            copyLabelTimer = setTimeout(function () {
              buttonEl.textContent = defaultLabel;
            }, 900);
          }
        },
        function () {
          if (generatedStatusEl) {
            generatedStatusEl.textContent = "Tap Copy Again to copy this URL.";
          }
        }
      );
    };

    if (copyGeneratedBtn) {
      copyGeneratedBtn.addEventListener("click", function () {
        var currentUrl = generatedUrlDisplay ? (generatedUrlDisplay.textContent || "").trim() : "";
        copyTextWithFeedback(currentUrl, copyGeneratedBtn, "Copy Again");
      });
    }

    if (typeof window.fetch === "function") {
      provisionForm.addEventListener("submit", function (evt) {
        evt.preventDefault();
        if (generateBtn) generateBtn.disabled = true;
        if (generatedStatusEl) generatedStatusEl.textContent = "Generating...";

        var fetchPromise = fetch("/api/tags/provision", {
          method: "POST",
          credentials: "same-origin",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ count: 1 }),
        }).then(function (resp) {
          if (!resp.ok) throw new Error("HTTP " + resp.status);
          return resp.json();
        });

        // Start clipboard write synchronously in the tap gesture via ClipboardItem when supported
        var clipboardPromise = null;
        if (
          navigator.clipboard &&
          typeof navigator.clipboard.write === "function" &&
          typeof ClipboardItem !== "undefined"
        ) {
          try {
            var urlBlobPromise = fetchPromise.then(function (data) {
              var tag = Array.isArray(data.tags) && data.tags[0];
              if (!tag || !tag.url) throw new Error("No URL returned");
              return new Blob([tag.url], { type: "text/plain" });
            });
            clipboardPromise = navigator.clipboard.write([
              new ClipboardItem({ "text/plain": urlBlobPromise }),
            ]);
          } catch (_err) {
            clipboardPromise = null;
          }
        }

        fetchPromise
          .then(function (data) {
            var tag = Array.isArray(data.tags) && data.tags[0];
            if (!tag || !tag.url) throw new Error("No tag returned");

            if (generatedUrlDisplay) generatedUrlDisplay.textContent = tag.url;
            if (openGeneratedLink) {
              openGeneratedLink.href = "/t/" + encodeURIComponent(tag.tag_id);
            }
            generatedTagBox.hidden = false;

            if (clipboardPromise) {
              return clipboardPromise.then(
                function () {
                  if (generatedStatusEl) generatedStatusEl.textContent = "Copied to clipboard.";
                },
                function () {
                  if (generatedStatusEl) {
                    generatedStatusEl.textContent = "Tap Copy Again to copy this URL.";
                  }
                }
              );
            }
            copyTextWithFeedback(tag.url, null, "");
            return null;
          })
          .catch(function () {
            if (generatedStatusEl) {
              generatedStatusEl.textContent = "Failed to generate tag — please try again.";
            }
            generatedTagBox.hidden = false;
          })
          .finally(function () {
            if (generateBtn) generateBtn.disabled = false;
          });
      });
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
    var regShelfSelect = document.getElementById("game-shelf-id");
    var regForm = regGameNameInput.closest("form");
    var regStatusEl = document.getElementById("game-name-status");
    var regExistingGameSelect = document.getElementById("existing-game-id");
    var setScoringMode = function (mode) {
      if (!regForm) return;
      regForm.querySelectorAll('input[name="scoring_mode"]').forEach(function (radio) {
        radio.checked = radio.value === mode;
      });
    };
    var defaultShelfId = regShelfSelect ? regShelfSelect.value : "";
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

    var populateFromExistingOption = function (opt) {
      if (!opt || !opt.value) {
        regGameNameInput.value = "";
        if (regBggIdInput) regBggIdInput.value = "";
        if (regShelfSelect) regShelfSelect.value = defaultShelfId;
        setScoringMode("highest");
        setStatus("");
        return;
      }
      regGameNameInput.value = opt.getAttribute("data-name") || opt.textContent || "";
      if (regBggIdInput) {
        regBggIdInput.value = opt.getAttribute("data-bgg-id") || "";
      }
      if (regShelfSelect) {
        var optShelfId = opt.getAttribute("data-shelf-id") || "";
        regShelfSelect.value = optShelfId || defaultShelfId;
      }
      var isNoPoints = opt.getAttribute("data-no-points") === "true";
      var isHighestWins = opt.getAttribute("data-highest-wins") !== "false";
      if (isNoPoints) {
        setScoringMode("no_points");
      } else if (!isHighestWins) {
        setScoringMode("lowest");
      } else {
        setScoringMode("highest");
      }
      closeMenu();
      setStatus(
        "Populated from " +
          regGameNameInput.value +
          " — edit fields above if needed, then tap Save Game Tag."
      );
    };

    if (regExistingGameSelect) {
      regExistingGameSelect.addEventListener("change", function () {
        var selectedOpt =
          regExistingGameSelect.options[regExistingGameSelect.selectedIndex] || null;
        populateFromExistingOption(selectedOpt);
      });
    }

    var selectItem = function (item) {
      regGameNameInput.value = item.name;
      if (regBggIdInput) {
        regBggIdInput.value = item.bgg_id != null ? String(item.bgg_id) : "";
      }
      if (regExistingGameSelect) {
        if (item.game_id && item.has_tag === false) {
          regExistingGameSelect.value = item.game_id;
          var matchedOpt =
            regExistingGameSelect.options[regExistingGameSelect.selectedIndex] || null;
          if (matchedOpt && matchedOpt.value === item.game_id) {
            populateFromExistingOption(matchedOpt);
            return;
          }
        } else {
          regExistingGameSelect.value = "";
        }
      }
      closeMenu();
      setStatus(
        item.bgg_id != null
          ? "Selected " + item.name + " (BGG #" + item.bgg_id + ")"
          : "Selected " + item.name
      );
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

  // 9. Phrase-gated destructive forms ([data-confirm-phrase])
  document.querySelectorAll("form[data-confirm-phrase]").forEach(function (formEl) {
    var expected = (formEl.getAttribute("data-confirm-phrase") || "").trim().toUpperCase();
    var phraseInput = formEl.querySelector('input[name="confirm_phrase"]');
    var submitBtn = formEl.querySelector('button[type="submit"]');
    if (!expected || !phraseInput || !submitBtn) return;

    var syncState = function () {
      var matches = (phraseInput.value || "").trim().toUpperCase() === expected;
      submitBtn.disabled = !matches;
    };

    phraseInput.addEventListener("input", syncState);
    formEl.addEventListener("submit", function (evt) {
      if ((phraseInput.value || "").trim().toUpperCase() !== expected) {
        evt.preventDefault();
        syncState();
      }
    });
    syncState();
  });

  // 10. Live theme preview on /settings
  var themeForm = document.getElementById("theme-form");
  if (themeForm) {
    themeForm.querySelectorAll('input[name="theme"]').forEach(function (radio) {
      radio.addEventListener("change", function () {
        if (radio.checked) {
          document.documentElement.setAttribute("data-theme", radio.value);
        }
      });
    });
  }

  // 11. New Play form source mode tabs & Add-to-Library shelf toggle (/plays/new)
  var newPlayForm = document.getElementById("new-play-form");
  if (newPlayForm) {
    var sourceModeInput = document.getElementById("new-play-source-mode");
    document.querySelectorAll("[data-play-source-tab]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var mode = btn.getAttribute("data-play-source-tab");
        if (sourceModeInput && mode) {
          sourceModeInput.value = mode;
        }
      });
    });

    var addToLibCheckbox = document.getElementById("adhoc-add-to-library");
    var adhocShelfWrap = document.getElementById("adhoc-shelf-wrap");
    if (addToLibCheckbox && adhocShelfWrap) {
      var syncShelfVis = function () {
        adhocShelfWrap.style.display = addToLibCheckbox.checked ? "" : "none";
      };
      addToLibCheckbox.addEventListener("change", syncShelfVis);
      syncShelfVis();
    }
  }

  // 12. Live Play Session Timer ([data-session-timer])
  function formatHMS(totalSeconds) {
    var s = Math.max(0, Math.floor(totalSeconds));
    var hrs = Math.floor(s / 3600);
    var mins = Math.floor((s % 3600) / 60);
    var secs = s % 60;
    return (
      (hrs < 10 ? "0" : "") +
      hrs +
      ":" +
      (mins < 10 ? "0" : "") +
      mins +
      ":" +
      (secs < 10 ? "0" : "") +
      secs
    );
  }

  function updateSessionTimers() {
    var nowSec = Math.floor(Date.now() / 1000);
    document.querySelectorAll("[data-session-timer]").forEach(function (el) {
      var status = el.getAttribute("data-status") || "";
      var startedAt = parseInt(el.getAttribute("data-started-at") || "0", 10);
      var pausedSeconds = parseInt(el.getAttribute("data-paused-seconds") || "0", 10);
      var pausedAt = parseInt(el.getAttribute("data-paused-at") || "0", 10);
      var endedAt = parseInt(el.getAttribute("data-ended-at") || "0", 10);

      if (!startedAt) {
        el.textContent = "00:00:00";
        return;
      }
      var ref = nowSec;
      if (endedAt) {
        ref = endedAt;
      } else if (status === "PAUSED" && pausedAt) {
        ref = pausedAt;
      }
      el.textContent = formatHMS(ref - startedAt - pausedSeconds);
    });
  }

  if (document.querySelector("[data-session-timer]")) {
    updateSessionTimers();
    setInterval(updateSessionTimers, 1000);
  }

  // 13. Inline + Add Player chip widget ([data-inline-add-player])
  document.querySelectorAll("[data-inline-add-player]").forEach(function (widget) {
    var input = widget.querySelector("[data-inline-player-input]");
    var btn = widget.querySelector("[data-inline-player-btn]");
    var statusEl = widget.querySelector("[data-inline-player-status]");
    var scope = widget.closest("form") || document;
    var container = scope.querySelector("[data-player-chip-container]");
    if (!input || !btn || !container) return;

    var setInlineStatus = function (msg, isError) {
      if (!statusEl) return;
      if (!msg) {
        statusEl.textContent = "";
        statusEl.hidden = true;
        statusEl.style.color = "";
        return;
      }
      statusEl.textContent = msg;
      statusEl.hidden = false;
      statusEl.style.color = isError ? "var(--danger)" : "";
    };

    var submitInlinePlayer = function () {
      var rawName = (input.value || "").trim();
      if (!rawName) {
        input.focus();
        return;
      }
      btn.disabled = true;
      setInlineStatus("Adding player...", false);
      fetch("/api/players", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name: rawName, is_default: false }),
      })
        .then(function (resp) {
          if (!resp.ok) {
            return resp
              .json()
              .catch(function () {
                return null;
              })
              .then(function (errData) {
                var detail =
                  errData && typeof errData.detail === "string"
                    ? errData.detail
                    : "HTTP " + resp.status;
                throw new Error(detail);
              });
          }
          return resp.json();
        })
        .then(function (data) {
          var player = data && data.player;
          if (!player || !player.player_id) {
            throw new Error("Invalid server response");
          }

          var existingInput = null;
          container.querySelectorAll('input[name="player_ids"]').forEach(function (cb) {
            if (cb.value === player.player_id) existingInput = cb;
          });
          if (existingInput) {
            existingInput.checked = true;
            existingInput.dispatchEvent(new Event("change", { bubbles: true }));
          } else {
            var label = document.createElement("label");
            label.className = "player-chip";
            var cb = document.createElement("input");
            cb.type = "checkbox";
            cb.name = "player_ids";
            cb.value = player.player_id;
            cb.checked = true;
            var span = document.createElement("span");
            span.textContent = player.name;
            label.appendChild(cb);
            label.appendChild(span);
            container.appendChild(label);
            cb.dispatchEvent(new Event("change", { bubbles: true }));
          }
          var hint = scope.querySelector("[data-no-players-hint]");
          if (hint) hint.style.display = "none";
          input.value = "";
          setInlineStatus("Added " + player.name + ".", false);
        })
        .catch(function (err) {
          var msg = err && err.message ? err.message : "request failed";
          setInlineStatus("Could not add player: " + msg, true);
        })
        .finally(function () {
          btn.disabled = false;
        });
    };

    btn.addEventListener("click", submitInlinePlayer);
    input.addEventListener("keydown", function (evt) {
      if (evt.key === "Enter") {
        evt.preventDefault();
        submitInlinePlayer();
      }
    });
  });

  // 13b. Live-save player checkboxes on /sessions/{session_id}
  document.querySelectorAll("form[data-session-players-url]").forEach(function (formEl) {
    var apiUrl = formEl.getAttribute("data-session-players-url");
    var container = formEl.querySelector("[data-player-chip-container]");
    var countEl = document.querySelector("[data-session-player-count]");
    var statusEl = formEl.querySelector("[data-inline-player-status]");
    if (!apiUrl || !container) return;

    var syncSessionPlayers = function () {
      var playerIds = [];
      container.querySelectorAll('input[name="player_ids"]:checked').forEach(function (cb) {
        playerIds.push(cb.value);
      });
      var keepGuestIds = [];
      container
        .querySelectorAll('input[name="keep_guest_source_ids"]:checked')
        .forEach(function (cb) {
          keepGuestIds.push(cb.value);
        });

      fetch(apiUrl, {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          player_ids: playerIds,
          keep_guest_source_ids: keepGuestIds,
        }),
      })
        .then(function (resp) {
          if (!resp.ok) throw new Error("HTTP " + resp.status);
          return resp.json();
        })
        .then(function (data) {
          var players = data && data.session && Array.isArray(data.session.players)
            ? data.session.players
            : null;
          if (countEl && players) {
            countEl.textContent = String(players.length);
          }
        })
        .catch(function (err) {
          if (statusEl) {
            statusEl.textContent =
              "Could not save players: " + (err && err.message ? err.message : "request failed");
            statusEl.hidden = false;
            statusEl.style.color = "var(--danger)";
          }
        });
    };

    container.addEventListener("change", function (evt) {
      if (evt.target && evt.target.matches('input[type="checkbox"]')) {
        syncSessionPlayers();
      }
    });
  });

  // 13c. Toggle Table Action location input on /register/{tag_id}
  var actionTypeSelect = document.getElementById("action-type");
  var actionLocationWrap = document.getElementById("action-location-wrap");
  if (actionTypeSelect && actionLocationWrap) {
    var syncActionLocationVis = function () {
      actionLocationWrap.style.display =
        actionTypeSelect.value === "START_TIMER" ? "" : "none";
    };
    actionTypeSelect.addEventListener("change", syncActionLocationVis);
    syncActionLocationVis();
  }

  // 14. Scorecard auto-winner highlight + Add Row ([data-scorecard-form])
  var scorecardForm = document.querySelector("[data-scorecard-form]");
  if (scorecardForm) {
    var highestWins = scorecardForm.getAttribute("data-highest-wins") !== "false";
    var noPoints = scorecardForm.getAttribute("data-no-points") === "true";
    var overrideInput = scorecardForm.querySelector("[data-winner-override-input]");
    var modeStatusEl = scorecardForm.querySelector("[data-winner-mode-status]");
    var resetAutoBtn = scorecardForm.querySelector("[data-reset-auto-winner]");
    var manualWinnerOverride = false;

    var syncManualHighlights = function () {
      scorecardForm.querySelectorAll("[data-scorecard-row]").forEach(function (row) {
        var cb = row.querySelector("[data-winner-checkbox]");
        row.classList.toggle("is-leader", Boolean(cb && cb.checked));
      });
    };

    var syncOverrideUi = function () {
      if (overrideInput) {
        overrideInput.value = manualWinnerOverride ? "1" : "0";
      }
      if (modeStatusEl) {
        modeStatusEl.textContent = manualWinnerOverride
          ? "Manual winner override"
          : "Winner auto-selected (" +
            (highestWins ? "Highest" : "Lowest") +
            " score wins)";
      }
      if (resetAutoBtn) {
        resetAutoBtn.hidden = !manualWinnerOverride;
      }
    };

    var refreshLeaders = function () {
      var rows = Array.prototype.slice.call(
        scorecardForm.querySelectorAll("[data-scorecard-row]")
      );
      if (noPoints || manualWinnerOverride) {
        syncManualHighlights();
        return;
      }

      var parsed = [];
      rows.forEach(function (row, idx) {
        var scoreEl = row.querySelector("[data-score-input]");
        var raw = scoreEl ? (scoreEl.value || "").trim() : "";
        var num = Number(raw);
        if (raw !== "" && isFinite(num)) {
          parsed.push({ idx: idx, score: num });
        }
      });

      if (parsed.length === 0) {
        rows.forEach(function (row) {
          var cb = row.querySelector("[data-winner-checkbox]");
          row.classList.remove("is-leader");
          if (cb) cb.checked = false;
        });
        return;
      }

      var bestScore = parsed[0].score;
      parsed.forEach(function (entry) {
        if (highestWins ? entry.score > bestScore : entry.score < bestScore) {
          bestScore = entry.score;
        }
      });

      rows.forEach(function (row) {
        var scoreEl = row.querySelector("[data-score-input]");
        var cb = row.querySelector("[data-winner-checkbox]");
        var raw = scoreEl ? (scoreEl.value || "").trim() : "";
        var num = Number(raw);
        var isLeader = raw !== "" && isFinite(num) && num === bestScore;
        row.classList.toggle("is-leader", isLeader);
        if (cb) cb.checked = isLeader;
      });
    };

    scorecardForm.addEventListener("change", function (evt) {
      if (evt.target && evt.target.matches("[data-winner-checkbox]")) {
        manualWinnerOverride = true;
        syncManualHighlights();
        syncOverrideUi();
      } else if (evt.target && evt.target.matches("[data-score-input]")) {
        refreshLeaders();
      }
    });
    scorecardForm.addEventListener("input", function (evt) {
      if (evt.target && evt.target.matches("[data-score-input]")) {
        refreshLeaders();
      }
    });
    if (resetAutoBtn) {
      resetAutoBtn.addEventListener("click", function () {
        manualWinnerOverride = false;
        syncOverrideUi();
        refreshLeaders();
      });
    }

    var addRowBtn = scorecardForm.querySelector("[data-add-scorecard-row]");
    var rowsContainer = scorecardForm.querySelector("[data-scorecard-rows]");
    if (addRowBtn && rowsContainer) {
      addRowBtn.addEventListener("click", function () {
        var currentRows = rowsContainer.querySelectorAll("[data-scorecard-row]");
        var nextIdx = currentRows.length;
        var row = document.createElement("div");
        row.className = "scorecard-row";
        row.setAttribute("data-scorecard-row", "");

        var pid = document.createElement("input");
        pid.type = "hidden";
        pid.name = "player_id";
        pid.value = "";
        var spid = document.createElement("input");
        spid.type = "hidden";
        spid.name = "source_player_id";
        spid.value = "";
        row.appendChild(pid);
        row.appendChild(spid);

        var topRow = document.createElement("div");
        topRow.className = "row";
        topRow.style.justifyContent = "space-between";

        var nameInput = document.createElement("input");
        nameInput.type = "text";
        nameInput.name = "player_name";
        nameInput.placeholder = "Player name";
        nameInput.style.fontWeight = "600";
        topRow.appendChild(nameInput);

        var winLabel = document.createElement("label");
        winLabel.className = "winner-toggle";
        var winCb = document.createElement("input");
        winCb.type = "checkbox";
        winCb.name = "winner_idx";
        winCb.value = String(nextIdx);
        winCb.setAttribute("data-winner-checkbox", "");
        var winSpan = document.createElement("span");
        winSpan.textContent = "Winner";
        winLabel.appendChild(winCb);
        winLabel.appendChild(winSpan);
        topRow.appendChild(winLabel);

        var startLabel = document.createElement("label");
        startLabel.className = "winner-toggle";
        var startRadio = document.createElement("input");
        startRadio.type = "radio";
        startRadio.name = "start_player_idx";
        startRadio.value = String(nextIdx);
        var startSpan = document.createElement("span");
        startSpan.textContent = "Start";
        startLabel.appendChild(startRadio);
        startLabel.appendChild(startSpan);
        topRow.appendChild(startLabel);
        row.appendChild(topRow);

        if (!noPoints) {
          var scoreWrap = document.createElement("div");
          scoreWrap.style.marginTop = "8px";
          var scoreLbl = document.createElement("label");
          scoreLbl.textContent = "Score";
          var scoreInp = document.createElement("input");
          scoreInp.type = "number";
          scoreInp.name = "score";
          scoreInp.step = "any";
          scoreInp.inputMode = "decimal";
          scoreInp.placeholder = "Enter score...";
          scoreInp.setAttribute("data-score-input", "");
          scoreWrap.appendChild(scoreLbl);
          scoreWrap.appendChild(scoreInp);
          row.appendChild(scoreWrap);
        } else {
          var hiddenScore = document.createElement("input");
          hiddenScore.type = "hidden";
          hiddenScore.name = "score";
          hiddenScore.value = "";
          row.appendChild(hiddenScore);
        }

        var roleInput = document.createElement("input");
        roleInput.type = "hidden";
        roleInput.name = "role";
        roleInput.value = "";
        var teamInput = document.createElement("input");
        teamInput.type = "hidden";
        teamInput.name = "team";
        teamInput.value = "";
        row.appendChild(roleInput);
        row.appendChild(teamInput);

        rowsContainer.appendChild(row);
        nameInput.focus();
      });
    }

    syncOverrideUi();
    refreshLeaders();
  }

  // 15. Mark BG Stats pushed beacon ([data-mark-pushed-url])
  document.querySelectorAll("[data-mark-pushed-url]").forEach(function (link) {
    link.addEventListener("click", function () {
      var url = link.getAttribute("data-mark-pushed-url");
      if (!url) return;
      if (navigator.sendBeacon) {
        navigator.sendBeacon(url, "");
      } else if (typeof window.fetch === "function") {
        fetch(url, { method: "POST", keepalive: true, credentials: "same-origin" });
      }
      var pill = document.querySelector("[data-bgstats-status-pill]");
      if (pill) {
        pill.textContent = "Sent to BG Stats";
        pill.classList.add("pill-success");
      }
    });
  });

  // 16. Sample Stream Title Preview on /settings
  var previewForm = document.getElementById("style-guide-preview-form");
  var previewBox = document.getElementById("preview-titles-box");
  if (previewForm && previewBox) {
    var previewBtn = document.getElementById("preview-titles-btn");
    var previewStatus = document.getElementById("preview-titles-status");
    var previewList = document.getElementById("preview-titles-list");
    var gameSelect = document.getElementById("preview-game-id");
    var gameNameInput = document.getElementById("preview-game-name");
    var playersInput = document.getElementById("preview-players");
    var styleForm = document.getElementById("style-guide-form");
    var isDevMode = previewForm.getAttribute("data-dev-mode") === "true";
    var clearHistoryBtn = document.getElementById("preview-clear-history-btn");
    var devPreviewHistory = [];

    var syncDevHistoryBtn = function () {
      if (!clearHistoryBtn) return;
      if (isDevMode && devPreviewHistory.length > 0) {
        clearHistoryBtn.hidden = false;
        clearHistoryBtn.textContent =
          "Clear Dev Preview History (" + devPreviewHistory.length + ")";
      } else {
        clearHistoryBtn.hidden = true;
      }
    };

    if (clearHistoryBtn && isDevMode) {
      clearHistoryBtn.addEventListener("click", function () {
        devPreviewHistory = [];
        syncDevHistoryBtn();
        if (previewStatus) {
          previewStatus.textContent = "Dev preview history cleared.";
        }
      });
    }

    previewForm.addEventListener("submit", function (evt) {
      evt.preventDefault();
      var gameId = gameSelect ? (gameSelect.value || "").trim() : "";
      var gameName = gameNameInput ? (gameNameInput.value || "").trim() : "";
      var players = playersInput ? (playersInput.value || "").trim() : "";

      if (!gameId && !gameName) {
        previewBox.hidden = false;
        if (previewList) previewList.innerHTML = "";
        if (previewStatus) {
          previewStatus.textContent = "Pick a game or type a game name first.";
        }
        return;
      }

      var payload = {
        game_id: gameId || null,
        game_name: gameName || null,
        players: players,
      };
      if (isDevMode) {
        payload.preview_recent_titles = devPreviewHistory.slice(0, 10);
      }
      if (styleForm) {
        var voiceEl = document.getElementById("voice-rules");
        var examplesEl = document.getElementById("example-titles");
        var avoidEl = document.getElementById("avoid-phrases");
        var avoidRepeatsEl = styleForm.querySelector('input[name="avoid_recent_ai_repeats"]');
        var useTwitchEl = styleForm.querySelector('input[name="use_twitch_history"]');
        if (voiceEl) payload.voice_rules = voiceEl.value;
        if (examplesEl) payload.example_titles = examplesEl.value;
        if (avoidEl) payload.avoid_phrases = avoidEl.value;
        if (avoidRepeatsEl) payload.avoid_recent_ai_repeats = Boolean(avoidRepeatsEl.checked);
        if (useTwitchEl) payload.use_twitch_history = Boolean(useTwitchEl.checked);
      }

      if (previewBtn) {
        previewBtn.disabled = true;
        previewBtn.textContent = "Generating...";
      }
      previewBox.hidden = false;
      if (previewList) previewList.innerHTML = "";
      if (previewStatus) previewStatus.textContent = "Generating sample titles...";

      fetch("/api/settings/style-guide/preview", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "same-origin",
        body: JSON.stringify(payload),
      })
        .then(function (res) {
          return res.json().then(function (data) {
            return { ok: res.ok, data: data };
          });
        })
        .then(function (result) {
          if (!result.ok) {
            if (previewStatus) {
              previewStatus.textContent =
                (result.data && result.data.detail) || "Failed to generate titles.";
            }
            return;
          }
          var titles = (result.data && result.data.titles) || [];
          if (isDevMode && titles.length > 0) {
            var merged = [];
            var seen = {};
            titles
              .map(function (t) {
                return (t.title || "").trim();
              })
              .concat(devPreviewHistory)
              .forEach(function (item) {
                if (!item) return;
                var key = item.toLowerCase();
                if (seen[key]) return;
                seen[key] = true;
                merged.push(item);
              });
            devPreviewHistory = merged.slice(0, 10);
            syncDevHistoryBtn();
          }
          if (previewList) {
            previewList.innerHTML = "";
            titles.forEach(function (entry) {
              var row = document.createElement("div");
              var titleText = entry.title || "";
              row.textContent = titles.length === 1 ? titleText : "\u2022 " + titleText;
              previewList.appendChild(row);
            });
          }
          if (previewStatus) {
            if (result.data && result.data.warning) {
              previewStatus.textContent = result.data.warning;
            } else {
              var noun = titles.length === 1 ? "title" : "titles";
              previewStatus.textContent =
                "Generated " +
                titles.length +
                " sample " +
                noun +
                " for " +
                result.data.game_name +
                ".";
            }
          }
        })
        .catch(function () {
          if (previewStatus) {
            previewStatus.textContent = "Network error while generating sample titles.";
          }
        })
        .finally(function () {
          if (previewBtn) {
            previewBtn.disabled = false;
            previewBtn.textContent = "Generate Sample Titles";
          }
        });
    });
  }

  // 17. AI Style Guide Assistant on /settings
  var coachBtn = document.getElementById("style-coach-btn");
  var coachPrompt = document.getElementById("style-coach-prompt");
  if (coachBtn && coachPrompt) {
    var coachStatus = document.getElementById("style-coach-status");
    var coachUndoBtn = document.getElementById("style-coach-undo-btn");
    var lastStyleSnapshot = null;

    var setCoachStatus = function (msg) {
      if (!coachStatus) return;
      coachStatus.hidden = !msg;
      coachStatus.textContent = msg || "";
    };

    if (coachUndoBtn) {
      coachUndoBtn.addEventListener("click", function () {
        if (!lastStyleSnapshot) return;
        var voiceEl = document.getElementById("voice-rules");
        var examplesEl = document.getElementById("example-titles");
        var avoidEl = document.getElementById("avoid-phrases");
        if (voiceEl) voiceEl.value = lastStyleSnapshot.voice_rules;
        if (examplesEl) examplesEl.value = lastStyleSnapshot.example_titles;
        if (avoidEl) avoidEl.value = lastStyleSnapshot.avoid_phrases;
        lastStyleSnapshot = null;
        coachUndoBtn.hidden = true;
        setCoachStatus("Reverted last AI edit.");
      });
    }

    coachBtn.addEventListener("click", function () {
      var instruction = (coachPrompt.value || "").trim();
      if (!instruction) {
        setCoachStatus("Enter an instruction for the AI assistant first.");
        coachPrompt.focus();
        return;
      }

      var voiceEl = document.getElementById("voice-rules");
      var examplesEl = document.getElementById("example-titles");
      var avoidEl = document.getElementById("avoid-phrases");
      var snapshot = {
        voice_rules: voiceEl ? voiceEl.value : "",
        example_titles: examplesEl ? examplesEl.value : "",
        avoid_phrases: avoidEl ? avoidEl.value : "",
      };

      var sampleRows = document.querySelectorAll("#preview-titles-list > div");
      var sampleTitles = [];
      sampleRows.forEach(function (row) {
        var text = (row.textContent || "").trim();
        if (text) sampleTitles.push(text);
      });

      coachBtn.disabled = true;
      coachBtn.textContent = "Refining style guide...";
      setCoachStatus("Asking the AI assistant to refine your style guide...");

      fetch("/api/settings/style-guide/refine", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "same-origin",
        body: JSON.stringify({
          instruction: instruction,
          voice_rules: snapshot.voice_rules,
          example_titles: snapshot.example_titles,
          avoid_phrases: snapshot.avoid_phrases,
          last_sample_titles: sampleTitles.slice(0, 10),
        }),
      })
        .then(function (res) {
          return res.json().then(function (data) {
            return { ok: res.ok, data: data };
          });
        })
        .then(function (result) {
          if (!result.ok) {
            setCoachStatus(
              (result.data && result.data.detail) || "Could not refine the style guide."
            );
            return;
          }
          lastStyleSnapshot = snapshot;
          if (voiceEl) voiceEl.value = result.data.voice_rules || "";
          if (examplesEl) {
            examplesEl.value = Array.isArray(result.data.example_titles)
              ? result.data.example_titles.join("\n")
              : "";
          }
          if (avoidEl) {
            avoidEl.value = Array.isArray(result.data.avoid_phrases)
              ? result.data.avoid_phrases.join(", ")
              : "";
          }
          coachPrompt.value = "";
          if (coachUndoBtn) coachUndoBtn.hidden = false;
          var summary = (result.data.summary || "Style guide updated.").trim();
          setCoachStatus(
            summary +
              " Applied to the fields above (unsaved) — test with Generate Sample Titles or click Save Style Guide."
          );
        })
        .catch(function () {
          setCoachStatus("Network error while contacting the AI assistant.");
        })
        .finally(function () {
          coachBtn.disabled = false;
          coachBtn.textContent = "Refine Style Guide with AI";
        });
    });
  }
})();
