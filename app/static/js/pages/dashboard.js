/**
 * Dashboard — refresh recommendations + render narrative markdown
 */
(function () {
  'use strict';

  let refreshInFlight = false;
  let digestSendInFlight = false;
  // Id of the last recommendation payload applied to the DOM — used to
  // discard stale poll snapshots that raced a newer manual refresh.
  let lastAppliedRecId = null;

  function renderNarrative(narrativeEl) {
    if (window.AURA_UI) {
      AURA_UI.renderMarkdown(narrativeEl);
    } else if (typeof marked !== 'undefined' && typeof DOMPurify !== 'undefined') {
      const html = marked.parse(narrativeEl.textContent || '');
      narrativeEl.innerHTML = DOMPurify.sanitize(html);
    }
    // No sanitizer available — leave plain text in place
  }

  // Scoped so a future second include of recommendation_card.html on the page
  // degrades gracefully instead of grabbing the wrong #narrativeContent.
  function findNarrativeEl() {
    return document.querySelector('.rec-side-card #narrativeContent');
  }

  function isStaleSnapshot(payload) {
    return (
      payload.id != null &&
      lastAppliedRecId != null &&
      Number(payload.id) < Number(lastAppliedRecId)
    );
  }

  function updateRecommendationsInPlace(payload) {
    if (!payload || typeof payload.narrative !== 'string' || !Array.isArray(payload.product_ids)) {
      return false;
    }

    const narrativeEl = findNarrativeEl();
    const recCard = document.querySelector('.rec-side-card');
    if (!narrativeEl || !recCard) return false;

    recCard.classList.remove('is-loading');
    narrativeEl.textContent = payload.narrative;
    renderNarrative(narrativeEl);
    if (payload.id != null) recCard.dataset.recommendationId = String(payload.id);

    // Update the real recommendation links (.rec-courses), not .rec-chips
    const productIds = payload.product_ids.slice(0, 4);
    const reasons = Array.isArray(payload.product_reasons) ? payload.product_reasons : [];

    function updateCourseLink(btn, productId) {
      if (!btn || productId == null) return;
      btn.href = '/course/' + encodeURIComponent(productId);
      btn.dataset.productId = String(productId);
      if (payload.id != null) btn.dataset.recommendationId = String(payload.id);
    }

    const primaryWrap = recCard.querySelector('.rec-primary');
    if (primaryWrap) {
      updateCourseLink(primaryWrap.querySelector('.rec-primary-btn'), productIds[0]);
      const chip = primaryWrap.querySelector('.rec-reason-chip');
      if (chip && reasons[0]) chip.textContent = reasons[0];
    }

    recCard.querySelectorAll('.rec-secondary').forEach(function (wrap, index) {
      updateCourseLink(wrap.querySelector('.rec-secondary-btn'), productIds[index + 1]);
      const chip = wrap.querySelector('.rec-reason-chip');
      const reason = reasons[index + 1];
      if (chip && reason) chip.textContent = reason;
    });

    const statusBadges = recCard.querySelector('.rec-status-badges');
    if (statusBadges) {
      while (statusBadges.firstChild) {
        statusBadges.removeChild(statusBadges.firstChild);
      }
      if (payload.quality_score != null) {
        const score = document.createElement('span');
        score.className = 'badge badge-cyan';
        score.textContent = 'score ' + payload.quality_score;
        statusBadges.appendChild(score);
      }
      if (payload.trigger_reason) {
        const trigger = document.createElement('span');
        trigger.className = 'badge';
        trigger.textContent = payload.trigger_reason;
        statusBadges.appendChild(trigger);
      }
    }

    if (payload.id != null) lastAppliedRecId = Number(payload.id);

    return true;
  }

  async function refreshRecs(options) {
    if (refreshInFlight) return;
    refreshInFlight = true;
    options = options || {};
    const silent = !!options.silent;
    const btn = document.getElementById('refreshBtn');

    if (window.AURA_UI) {
      AURA_UI.setButtonLoading(btn, true, 'Analyzing…');
    } else if (btn) {
      btn.disabled = true;
      btn.textContent = 'Analyzing…';
    }
    document.querySelector('.rec-side-card')?.classList.add('is-loading');

    try {
      const result = await window.AURA_API.refreshRecommendations();

      if (result.ok) {
        const body = result.data;
        // v2 fire-and-forget: 202 means the run was enqueued, not completed.
        if (body && (body.status === 'enqueued' || body.status === 'refresh_requested' || body.status === 'already_in_flight')) {
          if (!silent && window.AURA_UI) {
            AURA_UI.toast('Updating recommendations…', 'info');
          }
          setTimeout(async () => {
            try {
              const cur = await window.AURA_API.get('/api/recommendations/current');
              if (cur.status === 200 && !refreshInFlight) {
                updateRecommendationsInPlace(cur.data);
              }
            } catch (err) {
              /* transient network error — next 30s poll will catch up */
            }
          }, 4500);
          return;
        }
        if (!silent && window.AURA_UI) {
          AURA_UI.toast('Recommendations updated', 'success');
        }
        if (!updateRecommendationsInPlace(result.data)) {
          window.location.reload();
        }
        return;
      }

      const status = result.status;
      if (status === 401) {
        if (window.AURA_UI) AURA_UI.toast('Please sign in to refresh', 'info');
        window.location.href = '/login?next=/dashboard';
        return;
      }

      const msg =
        (result.data && result.data.detail) ||
        'Could not refresh right now. Explore more courses first.';
      if (window.AURA_UI) {
        AURA_UI.toast(typeof msg === 'string' ? msg : 'Refresh failed', 'error');
      }
    } catch (err) {
      console.error(err);
      if (window.AURA_UI) {
        AURA_UI.toast('Something went wrong while refreshing', 'error');
      }
    } finally {
      refreshInFlight = false;
      document.querySelector('.rec-side-card')?.classList.remove('is-loading');
      if (window.AURA_UI) {
        AURA_UI.setButtonLoading(btn, false);
      } else if (btn) {
        btn.disabled = false;
        btn.textContent = 'Refresh Recommendations';
      }
    }
  }

  // Single entry point for manual and tracker-triggered refreshes.
  window.triggerRecommendationRefresh = refreshRecs;
  window.refreshRecs = refreshRecs;

  // ---------- Daily digest ----------

  function setDigestStateText(enabled) {
    const stateEl = document.getElementById('digestToggleState');
    if (!stateEl) return;
    stateEl.textContent = enabled ? 'ON' : 'OFF';
    stateEl.className = enabled ? 'badge badge-success' : 'badge';
  }

  function setDigestStatus(message) {
    const statusEl = document.getElementById('digestStatus');
    if (!statusEl) return;
    statusEl.textContent = message || '';
    statusEl.hidden = !message;
  }

  async function loadDigestPreference() {
    const section = document.getElementById('digestSection');
    const toggle = document.getElementById('digestToggle');
    if (!section || !toggle) return;

    try {
      const res = await window.AURA_API.me();
      // Fail quiet — a dashboard visitor without a readable profile just
      // doesn't see the digest card.
      if (!res.ok || !res.data) {
        section.hidden = true;
        return;
      }
      const enabled = res.data.digest_emails_enabled === true;
      toggle.checked = enabled;
      setDigestStateText(enabled);
    } catch (err) {
      console.error(err);
      section.hidden = true;
    }
  }

  function bindDigestControls() {
    const section = document.getElementById('digestSection');
    const toggle = document.getElementById('digestToggle');
    const sendBtn = document.getElementById('digestSendNowBtn');
    if (!section || !toggle || !sendBtn) return;

    toggle.addEventListener('change', async function () {
      const desired = toggle.checked;
      const previous = !desired;
      toggle.disabled = true;
      try {
        const res = await window.AURA_API.patch('/auth/me/preferences', {
          json: { digest_emails_enabled: desired },
        });
        if (res.ok) {
          setDigestStateText(desired);
          setDigestStatus('Preference saved.');
          if (window.AURA_UI) AURA_UI.toast('Preference saved.', 'success');
        } else {
          toggle.checked = previous;
          const detail = res.data && res.data.detail;
          const msg = typeof detail === 'string' && detail
            ? detail
            : 'Could not save your digest preference. Please try again.';
          setDigestStatus(msg);
          if (window.AURA_UI) AURA_UI.toast(msg, 'error');
        }
      } catch (err) {
        console.error(err);
        toggle.checked = previous;
        setDigestStatus('Something went wrong while saving your preference.');
        if (window.AURA_UI) AURA_UI.toast('Something went wrong while saving your preference.', 'error');
      } finally {
        toggle.disabled = false;
      }
    });

    sendBtn.addEventListener('click', async function () {
      if (digestSendInFlight) return;
      digestSendInFlight = true;
      sendBtn.disabled = true;
      try {
        const res = await window.AURA_API.post('/recommendations/digest/send-now', { json: {} });
        const result = res.data && typeof res.data.status === 'string' ? res.data.status : null;

        let msg;
        let type;
        if (res.status === 200 && result === 'sent') {
          msg = 'Digest sent — check your inbox.';
          type = 'success';
        } else if (result === 'skipped_duplicate') {
          msg = "You're all caught up — nothing new since your last digest.";
          type = 'info';
        } else if (result === 'skipped_budget') {
          msg = 'Daily digest budget reached — try again tomorrow.';
          type = 'info';
        } else if (result === 'failed') {
          msg = "Couldn't send the digest right now. Please try again later.";
          type = 'error';
        } else if (res.status === 429) {
          msg = 'Already sent recently — try again in a few minutes.';
          type = 'info';
        } else if (res.status === 503) {
          msg = 'Recommendations are temporarily unavailable.';
          type = 'error';
        } else {
          msg = 'Something went wrong while sending the digest.';
          type = 'error';
        }

        setDigestStatus(msg);
        if (window.AURA_UI) AURA_UI.toast(msg, type);
      } catch (err) {
        console.error(err);
        const msg = 'Something went wrong while sending the digest.';
        setDigestStatus(msg);
        if (window.AURA_UI) AURA_UI.toast(msg, 'error');
      } finally {
        digestSendInFlight = false;
        sendBtn.disabled = false;
      }
    });
  }


  function init() {
    const narrativeEl = findNarrativeEl();
    if (narrativeEl) renderNarrative(narrativeEl);

    // Poll for fresh recommendations every 30s; never fight a manual refresh
    if (findNarrativeEl()) {
      setInterval(async () => {
        if (refreshInFlight) return;
        try {
          const res = await window.AURA_API.get('/api/recommendations/current');
          // Ignore 204 (nothing yet), non-OK statuses, and stale snapshots
          // from a poll that started before a newer manual refresh completed.
          // Manual refreshes bypass this guard and always apply.
          if (res.status === 200 && res.data && !refreshInFlight && !isStaleSnapshot(res.data)) {
            updateRecommendationsInPlace(res.data);
          }
        } catch (err) {
          /* transient network error — ignore */
        }
      }, 30000);
    }

    const btn = document.getElementById('refreshBtn');
    if (btn) {
      btn.addEventListener('click', function (e) {
        e.preventDefault();
        refreshRecs();
      });
    }

    // Course card clicks on dashboard
    document.querySelectorAll('.course-card[data-course-id]').forEach(function (card) {
      card.addEventListener('click', function () {
        if (window.SmartTracker) {
          SmartTracker.trackCourseClick(
            card.dataset.courseId,
            card.dataset.courseTitle || '',
            { source: 'dashboard' }
          );
        }
      });
    });

    // Daily digest — bind first, then load saved preference
    bindDigestControls();
    loadDigestPreference();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
