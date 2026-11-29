/**
 * AURA / CourseStore — Behavior Tracker
 * Batches events and flushes every 5s or 20 events.
 * Uses sendBeacon on unload so tracking never blocks the UI.
 *
 * Event types:
 *   page_view | course_impression | course_click | course_view
 *   search | wishlist | syllabus_view | enroll_preview | time_on_page
 *   rec_click | rec_dismiss
 *   faq_expand | instructor_view | share
 *
 * High-intent (TriggerEngine): wishlist | enroll_preview | syllabus_view
 */
(function (global) {
  'use strict';

  const ENDPOINT = '/api/events/batch';
  const BATCH_FLUSH_INTERVAL_MS = 5000;
  const MAX_QUEUE_SIZE = 20;
  const SESSION_KEY = 'coursestore_session_id';
  // Backend caps each batch at 50 events — never send/re-queue more per flush.
  const MAX_BATCH_SIZE = 50;
  // After a 429 (rate limited), pause flushing this long — events stay queued.
  const RATE_LIMIT_BACKOFF_MS = 30000;
  // Rotate the session after this much idle time. The trigger engine counts
  // events per session (>= 5 → agent run); an ever-lasting session id would
  // turn that threshold into a lifetime counter and fire the LLM agent forever.
  const SESSION_IDLE_TTL_MS = 60 * 60 * 1000; // 60 minutes

  let queue = [];
  let sessionId = getOrCreateSessionId();
  let lastVisibleTime = null;
  let flushTimer = null;
  let started = false;
  let droppedCount = 0;
  let backoffUntil = 0;
  const impressedCourseIds = new Set();

  // Hard-cap the queue; account for anything sliced off so drops are visible.
  function trimQueue() {
    const dropped = queue.length - MAX_BATCH_SIZE;
    if (dropped <= 0) return;
    queue = queue.slice(0, MAX_BATCH_SIZE);
    droppedCount += dropped;
    console.warn(
      '[SmartTracker] dropped ' + dropped + ' event(s) — total dropped: ' + droppedCount
    );
  }

  function getOrCreateSessionId() {
    try {
      let id = null;
      const raw = localStorage.getItem(SESSION_KEY);
      if (raw) {
        try {
          const data = JSON.parse(raw);
          if (data && data.id) {
            const lastSeen = Number(data.ts) || 0;
            if (Date.now() - lastSeen <= SESSION_IDLE_TTL_MS) {
              id = data.id;
            }
          }
        } catch (e) {
          id = raw; // legacy plain-string value, keep it
        }
      }
      if (!id) {
        id = 'sess_' + Math.random().toString(36).slice(2, 12) + Date.now().toString(36);
      }
      localStorage.setItem(SESSION_KEY, JSON.stringify({ id: id, ts: Date.now() }));
      return id;
    } catch {
      return 'sess_' + Date.now().toString(36);
    }
  }

  function touchSession() {
    try {
      localStorage.setItem(SESSION_KEY, JSON.stringify({ id: sessionId, ts: Date.now() }));
    } catch (e) {
      /* storage unavailable — ignore */
    }
  }

  function generateIdempotencyKey() {
    return 'evt_' + Math.random().toString(36).slice(2, 10) + '_' + Date.now().toString(36);
  }

  function safeParseInt(value) {
    if (value == null || value === '') return null;
    const n = parseInt(value, 10);
    return Number.isFinite(n) ? n : null;
  }

  /**
   * Optional: after a high-intent trigger, nudge UI refresh
   */
  function maybeRefreshRecommendations(trigger) {
    if (!trigger || !trigger.should_run_agent) return;

    if (typeof global.triggerRecommendationRefresh === 'function') {
      try {
        global.triggerRecommendationRefresh({ silent: true });
        return;
      } catch (e) {
        console.warn('[SmartTracker] triggerRecommendationRefresh failed', e);
      }
    }

    if (typeof global.refreshRecs === 'function') {
      try {
        global.refreshRecs({ silent: true });
        return;
      } catch (e) {
        console.warn('[SmartTracker] refreshRecs failed', e);
      }
    }

    const btn =
      document.getElementById('refreshBtn') ||
      document.getElementById('refresh-recs-btn');
    if (btn && !btn.disabled) {
      btn.click();
    }
  }

  function buildEvent(eventType, payload, idempotencyKey) {
    return {
      session_id: sessionId,
      event_type: eventType,
      payload_json: payload && typeof payload === 'object' ? payload : {},
      idempotency_key: idempotencyKey || generateIdempotencyKey(),
    };
  }

  function csrfHeader() {
    // Self-sufficient: works even if core/api.js failed to load
    try {
      var m = document.cookie.match(/(?:^|;\s*)csrf_token=([^;]+)/);
      return m ? decodeURIComponent(m[1]) : '';
    } catch (e) {
      return '';
    }
  }

  function flush(isUnload) {
    if (Date.now() < backoffUntil) return;
    if (queue.length === 0) return;

    touchSession();

    const eventsToSend = queue.splice(0, queue.length);

    // Backend caps batch size — split oversized queues into sequential chunks
    const chunks = [];
    for (let i = 0; i < eventsToSend.length; i += MAX_BATCH_SIZE) {
      chunks.push(eventsToSend.slice(i, i + MAX_BATCH_SIZE));
    }

    // NOTE: navigator.sendBeacon cannot attach custom headers, so it can never
    // pass CSRF validation. keepalive fetch carries the header and survives
    // page unload in all modern browsers — use it for the unload path too.
    const token = csrfHeader();

    const sendChunk = function (chunk) {
      if (global.AURA_API && typeof global.AURA_API.postEvents === 'function') {
        return isUnload
          ? global.AURA_API.postEvents(chunk, { keepalive: true })
          : global.AURA_API.postEvents(chunk);
      }
      return fetch(ENDPOINT, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          Accept: 'application/json',
          'X-CSRF-Token': token,
        },
        body: JSON.stringify({ events: chunk }),
        credentials: 'include',
        keepalive: true,
      }).then(function (res) {
        if (!res.ok) throw new Error('events status ' + res.status);
        return res.json().catch(function () {
          return null;
        });
      }).then(function (data) {
        return { ok: true, data: data };
      });
    };

    // Send sequentially; on failure, re-queue whatever never made it.
    // On unload only the first chunk is attempted with keepalive — later
    // chunks are re-queued (pagehide may not be final, e.g. bfcache).
    let pending = chunks.slice();
    if (isUnload && pending.length > 1) {
      const rest = pending.slice(1).reduce(function (acc, c) { return acc.concat(c); }, []);
      queue = rest.concat(queue);
      trimQueue();
      pending = pending.slice(0, 1);
    }

    const sendNext = function () {
      const chunk = pending.shift();
      if (!chunk) return Promise.resolve();
      return sendChunk(chunk).then(function (result) {
        // Normalize rate-limit responses so both send paths hit the backoff below
        if (result && result.status === 429) {
          throw new Error('events status 429');
        }
        const data = result && result.data ? result.data : result;
        if (data && data.trigger) {
          maybeRefreshRecommendations(data.trigger);
        }
        return sendNext();
      }).catch(function (err) {
        pending.unshift(chunk);
        throw err;
      });
    };

    sendNext().catch(function (err) {
      console.warn('[SmartTracker] flush error', err);
      if (
        (err && err.message && String(err.message).indexOf('429') !== -1) ||
        (err && err.status === 429)
      ) {
        backoffUntil = Date.now() + RATE_LIMIT_BACKOFF_MS;
      }
      const unsent = pending.reduce(function (acc, c) { return acc.concat(c); }, []);
      if (unsent.length > 0) {
        queue = unsent.concat(queue);
        trimQueue();
      }
    });
  }

  function track(eventType, payload, idempotencyKey) {
    if (!eventType || typeof eventType !== 'string') return;

    queue.push(buildEvent(eventType, payload || {}, idempotencyKey));

    // Keep the queue capped even while flush() is paused by backoff
    trimQueue();

    if (queue.length >= MAX_QUEUE_SIZE) {
      flush(false);
    }
  }

  function trackCourseClick(courseId, title, extra) {
    const payload = Object.assign(
      {
        course_id: safeParseInt(courseId),
        title: title || '',
      },
      extra || {}
    );
    track('course_click', payload);
  }

  function trackCourseView(courseId, title) {
    track('course_view', {
      course_id: safeParseInt(courseId),
      title: title || '',
    });
  }

  function trackSearch(query) {
    if (!query || !String(query).trim()) return;
    track('search', { query: String(query).trim() });
  }

  function trackWishlist(courseId, title) {
    track('wishlist', {
      course_id: safeParseInt(courseId),
      title: title || '',
    });
  }

  function trackSyllabusView(courseId) {
    track('syllabus_view', {
      course_id: safeParseInt(courseId),
    });
  }

  function trackEnrollPreview(courseId, title) {
    track('enroll_preview', {
      course_id: safeParseInt(courseId),
      title: title || '',
    });
  }

  function trackFaqExpand(courseId, title, question) {
    track('faq_expand', {
      course_id: safeParseInt(courseId),
      title: title || '',
      question: question || '',
    });
  }

  function trackInstructorView(courseId, title) {
    track('instructor_view', {
      course_id: safeParseInt(courseId),
      title: title || '',
    });
  }

  function trackShare(courseId, title, url) {
    track('share', {
      course_id: safeParseInt(courseId),
      title: title || '',
      url: url || (typeof window !== 'undefined' ? window.location.href : ''),
    });
  }

  function trackRecommendationClick(recommendationId, productId) {
    track('rec_click', {
      recommendation_id: safeParseInt(recommendationId),
      product_id: safeParseInt(productId),
    });
  }

  function trackRecommendationDismiss(recommendationId) {
    track('rec_dismiss', {
      recommendation_id: safeParseInt(recommendationId),
    });
  }

  function bindImpressionObserver() {
    if (!('IntersectionObserver' in global)) return;

    const observer = new IntersectionObserver(
      function (entries, obs) {
        entries.forEach(function (entry) {
          if (!entry.isIntersecting) return;
          const card = entry.target;
          const courseId = card.getAttribute('data-course-id');
          if (!courseId) return;
          if (impressedCourseIds.has(courseId)) {
            obs.unobserve(card);
            return;
          }

          impressedCourseIds.add(courseId);
          track('course_impression', {
            course_id: safeParseInt(courseId),
            title: card.getAttribute('data-course-title') || '',
          });
          obs.unobserve(card);
        });
      },
      { threshold: 0.5 }
    );

    document.querySelectorAll('[data-course-id]').forEach(function (el) {
      observer.observe(el);
    });
  }

  function bindDelegatedClicks() {
    document.body.addEventListener('click', function (e) {
      const target = e.target.closest('[data-track-action]');
      if (!target) return;

      // Prefer <details> toggle handler for FAQ (course.js) — still allow click signal
      const action = target.getAttribute('data-track-action');
      if (!action) return;

      const courseId = target.getAttribute('data-course-id');
      const title = target.getAttribute('data-course-title') || '';

      const payload = {
        course_id: safeParseInt(courseId),
        title: title,
      };

      if (action === 'share') {
        payload.url = window.location.href;
      }

      track(action, payload);
    });
  }

  function bindUnload() {
    document.addEventListener('visibilitychange', function () {
      if (document.visibilityState === 'hidden') {
        // Send only the delta since the page last became visible
        if (lastVisibleTime !== null) {
          const seconds = Math.round((Date.now() - lastVisibleTime) / 1000);
          track('time_on_page', {
            url: window.location.pathname,
            time_spent_seconds: seconds,
          });
        }
        flush(true);
      } else if (document.visibilityState === 'visible') {
        lastVisibleTime = Date.now();
      }
    });

    window.addEventListener('pagehide', function () {
      flush(true);
    });
  }

  function start() {
    if (started) return;
    started = true;

    // Only accrue time_on_page if the page loaded in the foreground
    if (document.visibilityState === 'visible') {
      lastVisibleTime = Date.now();
    }

    track('page_view', {
      url: window.location.pathname,
      referrer: document.referrer || null,
      title: document.title || '',
    });

    bindImpressionObserver();
    bindDelegatedClicks();
    bindUnload();

    flushTimer = setInterval(function () {
      flush(false);
    }, BATCH_FLUSH_INTERVAL_MS);
  }

  function init() {
    start();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }

  global.SmartTracker = {
    track: track,
    flush: flush,
    getSessionId: function () {
      return sessionId;
    },
    trackCourseClick: trackCourseClick,
    trackCourseView: trackCourseView,
    trackSearch: trackSearch,
    trackWishlist: trackWishlist,
    trackSyllabusView: trackSyllabusView,
    trackEnrollPreview: trackEnrollPreview,
    trackFaqExpand: trackFaqExpand,
    trackInstructorView: trackInstructorView,
    trackShare: trackShare,
    trackRecommendationClick: trackRecommendationClick,
    trackRecommendationDismiss: trackRecommendationDismiss,
  };

  global.trackRecommendationClick = trackRecommendationClick;
  global.trackRecommendationDismiss = trackRecommendationDismiss;
})(window);