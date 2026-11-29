/**
 * Catalog — category + level + keyword filters + course click tracking
 */
(function () {
  'use strict';

  var activeCategory = 'all';
  var activeLevel = 'all';
  var activeQuery = '';

  function updateFilterUrl(filter) {
    var url = new URL(window.location.href);
    if (filter === 'all') {
      url.searchParams.delete('category');
    } else {
      url.searchParams.set('category', filter);
    }
    window.history.pushState({}, '', url.pathname + url.search + url.hash);
  }

  function applyFilters(options) {
    options = options || {};
    var visibleCount = 0;
    var q = activeQuery.trim().toLowerCase();

    document.querySelectorAll('#catalogGrid .course-card').forEach(function (card) {
      var category = card.getAttribute('data-category') || '';
      var level = card.getAttribute('data-level') || '';
      var text = (card.textContent || '').toLowerCase();

      var catMatch = activeCategory === 'all' || category === activeCategory;
      var levelMatch = activeLevel === 'all' || level === activeLevel;
      var queryMatch = !q || text.indexOf(q) !== -1;

      var show = catMatch && levelMatch && queryMatch;
      card.style.display = show ? '' : 'none';
      if (show) visibleCount += 1;
    });

    var countEl = document.getElementById('catalogCount');
    if (countEl) countEl.textContent = String(visibleCount);

    var emptyEl = document.getElementById('catalogNoMatches');
    if (emptyEl) emptyEl.hidden = visibleCount > 0;

    if (options.updateUrl) updateFilterUrl(activeCategory);
    if (!options.silent && window.SmartTracker && options.trackCategory) {
      SmartTracker.track('filter', { category: activeCategory });
    }
  }

  function initFromQuery() {
    try {
      var params = new URLSearchParams(window.location.search);
      var category = params.get('category');
      if (!category) return;

      var btn = document.querySelector('#filters .filter-btn[data-filter="' + CSS.escape(category) + '"]');
      if (btn) {
        document.querySelectorAll('#filters .filter-btn').forEach(function (b) {
          b.classList.remove('active');
        });
        btn.classList.add('active');
        activeCategory = category;
        applyFilters({ silent: true });
      }
    } catch (e) {
      console.warn('[catalog] query filter failed', e);
    }
  }

  function init() {
    document.querySelectorAll('#filters .filter-btn').forEach(function (btn) {
      btn.addEventListener('click', function () {
        document.querySelectorAll('#filters .filter-btn').forEach(function (b) {
          b.classList.remove('active');
        });
        btn.classList.add('active');
        activeCategory = btn.dataset.filter || 'all';
        applyFilters({ updateUrl: true, trackCategory: true });
      });
    });

    document.querySelectorAll('#levelFilters .level-btn').forEach(function (btn) {
      btn.addEventListener('click', function () {
        document.querySelectorAll('#levelFilters .level-btn').forEach(function (b) {
          b.classList.remove('active');
        });
        btn.classList.add('active');
        activeLevel = btn.dataset.level || 'all';
        applyFilters({ silent: true });
      });
    });

    var searchInput = document.getElementById('catalogSearch');
    if (searchInput) {
      searchInput.addEventListener('input', function () {
        activeQuery = searchInput.value || '';
        applyFilters({ silent: true });
      });
    }

    var resetBtn = document.getElementById('resetCatalogFilters');
    if (resetBtn) {
      resetBtn.addEventListener('click', function () {
        activeCategory = 'all';
        activeLevel = 'all';
        activeQuery = '';
        if (searchInput) searchInput.value = '';
        document.querySelectorAll('#filters .filter-btn').forEach(function (b) {
          b.classList.toggle('active', b.dataset.filter === 'all');
        });
        document.querySelectorAll('#levelFilters .level-btn').forEach(function (b) {
          b.classList.toggle('active', b.dataset.level === 'all');
        });
        applyFilters({ updateUrl: true, silent: true });
      });
    }

    document.querySelectorAll('.course-card[data-course-id]').forEach(function (card) {
      card.addEventListener('click', function (e) {
        if (e.target.closest('button')) return;
        if (window.SmartTracker) {
          SmartTracker.trackCourseClick(
            card.dataset.courseId,
            card.dataset.courseTitle || '',
            { source: 'catalog' }
          );
        }
      });
    });

    initFromQuery();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
