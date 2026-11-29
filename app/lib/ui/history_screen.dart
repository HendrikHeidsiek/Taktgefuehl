import 'dart:async';

import 'package:flutter/material.dart';
import 'package:provider/provider.dart';
import 'package:url_launcher/url_launcher.dart';

import '../api.dart';
import '../models.dart';
import '../state/data.dart';
import 'mixes_screen.dart';
import 'theme.dart';
import 'widgets.dart';

/// The songs you played, filterable. Pick one or more and the server builds a mix around them.
class HistoryScreen extends StatefulWidget {
  const HistoryScreen({super.key});
  @override
  State<HistoryScreen> createState() => _HistoryScreenState();
}

const _periods = {
  0: 'Gesamte Zeit',
  7: 'Letzte 7 Tage',
  30: 'Letzte 30 Tage',
  90: 'Letzte 90 Tage',
  365: 'Letztes Jahr',
};
const _sorts = {'recent': 'Zuletzt gehört', 'plays': 'Am häufigsten', 'title': 'Titel A–Z'};
const _pageSize = 100;
const maxSeeds = 20; // as on the server

class _HistoryScreenState extends State<HistoryScreen> {
  final _search = TextEditingController();
  Timer? _debounce;
  int _days = 0;
  int? _phase;
  bool _liked = false;
  bool _own = false;
  String _sort = 'recent';

  List<HistorySong> _songs = [];
  int _total = 0;
  bool _loading = false;
  String? _error;
  int _request = 0; // answers of older requests are dropped when the filters changed in between

  final Map<String, HistorySong> _selected = {}; // in the order they were picked
  int? _lastSync; // reloads when the server has synced new plays

  @override
  void initState() {
    super.initState();
    _load();
  }

  @override
  void dispose() {
    _debounce?.cancel();
    _search.dispose();
    super.dispose();
  }

  bool get _filtered => _search.text.trim().isNotEmpty || _days > 0 || _phase != null || _liked || _own;

  Future<void> _load({bool more = false}) async {
    final store = context.read<Store>();
    if (!store.session.loggedIn) return;
    final request = ++_request;
    setState(() {
      _loading = true;
      _error = null;
    });
    try {
      final page = await store.api.history(
        q: _search.text.trim(),
        phase: _phase,
        days: _days,
        liked: _liked,
        own: _own,
        sort: _sort,
        limit: _pageSize,
        offset: more ? _songs.length : 0,
      );
      if (!mounted || request != _request) return;
      setState(() {
        _songs = more ? [..._songs, ...page.songs] : page.songs;
        _total = page.total;
      });
    } on ApiException catch (e) {
      if (mounted && request == _request) setState(() => _error = e.message);
    } finally {
      if (mounted && request == _request) setState(() => _loading = false);
    }
  }

  void _changed(VoidCallback change) {
    setState(change);
    _load();
  }

  void _toggle(HistorySong s) {
    setState(() {
      if (_selected.remove(s.videoId) == null) {
        if (_selected.length >= maxSeeds) {
          showMessage(context, 'Höchstens $maxSeeds Songs pro Mix.');
          return;
        }
        _selected[s.videoId] = s;
      }
    });
  }

  Future<void> _createMix() async {
    final seeds = [for (final s in _selected.values) Song(videoId: s.videoId, title: s.title, artist: s.artist)];
    final created = await Navigator.of(context).push<bool>(MaterialPageRoute(builder: (_) => MixEditor(seeds: seeds)));
    if (created == true && mounted) setState(_selected.clear);
  }

  void _reset() {
    _search.clear();
    _changed(() {
      _days = 0;
      _phase = null;
      _liked = false;
      _own = false;
    });
  }

  @override
  Widget build(BuildContext context) {
    final store = context.watch<Store>();
    final c = context.c;
    final phaseName = store.phases.where((p) => p.id == _phase).firstOrNull?.name;
    final sync = store.status?.lastSync;
    if (sync != null && sync != _lastSync) {
      if (_lastSync != null) WidgetsBinding.instance.addPostFrameCallback((_) => _load());
      _lastSync = sync;
    }
    return Scaffold(
      backgroundColor: c.grouped,
      bottomNavigationBar: _selected.isEmpty
          ? null
          : _SelectionBar(count: _selected.length, onClear: () => setState(_selected.clear), onCreate: _createMix),
      body: RefreshIndicator(
        onRefresh: _load,
        child: ListView(
          padding: const EdgeInsets.only(bottom: 24),
          children: [
            SafeArea(
              bottom: false,
              child: Padding(
                padding: const EdgeInsets.fromLTRB(32, 24, 32, 4),
                child: Text('Verlauf', style: context.t.displaySmall),
              ),
            ),
            Padding(
              padding: const EdgeInsets.fromLTRB(32, 0, 32, 16),
              child: Text(
                'Wähle einen oder mehrere Songs. Taktgefühl macht daraus einen Mix mit Songs, die ähnlich klingen.',
                style: context.t.bodyMedium!.copyWith(color: c.secondary),
              ),
            ),
            Padding(
              padding: const EdgeInsets.fromLTRB(16, 0, 16, 8),
              child: TextField(
                controller: _search,
                textInputAction: TextInputAction.search,
                decoration: InputDecoration(
                  hintText: 'Titel, Interpret oder Album',
                  prefixIcon: const Icon(Icons.search),
                  suffixIcon: _search.text.isEmpty
                      ? null
                      : IconButton(
                          tooltip: 'Suche leeren',
                          icon: const Icon(Icons.close),
                          onPressed: () => _changed(_search.clear),
                        ),
                  filled: true,
                  fillColor: c.card,
                  border: OutlineInputBorder(borderRadius: BorderRadius.circular(14), borderSide: BorderSide.none),
                ),
                onChanged: (_) {
                  setState(() {}); // the clear button
                  _debounce?.cancel();
                  _debounce = Timer(const Duration(milliseconds: 350), _load);
                },
                onSubmitted: (_) {
                  _debounce?.cancel();
                  _load();
                },
              ),
            ),
            SingleChildScrollView(
              scrollDirection: Axis.horizontal,
              padding: const EdgeInsets.symmetric(horizontal: 16),
              child: Row(
                children: [
                  _MenuChip<int>(
                    label: _periods[_days]!,
                    active: _days > 0,
                    icon: Icons.calendar_today_outlined,
                    items: _periods,
                    onSelected: (v) => _changed(() => _days = v),
                  ),
                  const SizedBox(width: 8),
                  _MenuChip<int?>(
                    label: phaseName ?? 'Alle Phasen',
                    active: _phase != null,
                    icon: Icons.bubble_chart_outlined,
                    items: {null: 'Alle Phasen', for (final p in store.phases) p.id: p.name},
                    onSelected: (v) => _changed(() => _phase = v),
                  ),
                  const SizedBox(width: 8),
                  FilterChip(
                    label: const Text('Mit Like'),
                    selected: _liked,
                    onSelected: (v) => _changed(() => _liked = v),
                  ),
                  const SizedBox(width: 8),
                  FilterChip(
                    label: const Text('Ohne Mix-Wiedergaben'),
                    tooltip: 'Nur Wiedergaben, die du selbst gewählt hast, nicht die aus Taktgefühl-Mixen',
                    selected: _own,
                    onSelected: (v) => _changed(() => _own = v),
                  ),
                  const SizedBox(width: 8),
                  _MenuChip<String>(
                    label: _sorts[_sort]!,
                    active: false,
                    icon: Icons.sort,
                    items: _sorts,
                    onSelected: (v) => _changed(() => _sort = v),
                  ),
                ],
              ),
            ),
            Padding(
              padding: const EdgeInsets.fromLTRB(32, 12, 32, 8),
              child: Row(
                children: [
                  Expanded(
                    child: Text(
                      _loading && _songs.isEmpty ? 'Lädt …' : '$_total ${_total == 1 ? 'Song' : 'Songs'}',
                      style: context.t.labelSmall!.copyWith(letterSpacing: .4),
                    ),
                  ),
                  if (_filtered) TextButton(onPressed: _reset, child: const Text('Filter zurücksetzen')),
                ],
              ),
            ),
            if (_error != null)
              Padding(
                padding: const EdgeInsets.symmetric(horizontal: 32, vertical: 8),
                child: Text(_error!, style: context.t.bodyMedium!.copyWith(color: c.danger)),
              ),
            if (!_loading && _error == null && _songs.isEmpty)
              EmptyState(
                icon: Icons.history,
                title: _filtered ? 'Nichts gefunden' : 'Noch kein Verlauf',
                text: _filtered
                    ? 'Kein gehörter Song passt zu diesen Filtern.'
                    : 'Sobald der Server deinen Verlauf aus YouTube Music abgeglichen hat, stehen die Songs hier.',
              ),
            if (_songs.isNotEmpty)
              Padding(
                padding: const EdgeInsets.symmetric(horizontal: 16),
                child: Container(
                  decoration: BoxDecoration(color: c.card, borderRadius: BorderRadius.circular(14)),
                  clipBehavior: Clip.antiAlias,
                  child: Column(
                    children: [
                      for (final (i, s) in _songs.indexed) ...[
                        if (i > 0) const Divider(indent: 64, height: 1),
                        _SongTile(s, selected: _selected.containsKey(s.videoId), onTap: () => _toggle(s)),
                      ],
                    ],
                  ),
                ),
              ),
            if (_songs.length < _total)
              Padding(
                padding: const EdgeInsets.fromLTRB(16, 12, 16, 0),
                child: OutlinedButton(
                  onPressed: _loading ? null : () => _load(more: true),
                  child: Text(_loading ? 'Lädt …' : 'Weitere laden (${_total - _songs.length})'),
                ),
              ),
          ],
        ),
      ),
    );
  }
}

class _SongTile extends StatelessWidget {
  final HistorySong s;
  final bool selected;
  final VoidCallback onTap;
  const _SongTile(this.s, {required this.selected, required this.onTap});

  @override
  Widget build(BuildContext context) {
    final c = context.c;
    final when = s.lastAt == 0 ? '' : '${s.approx ? 'etwa ' : ''}${fmtRelative(s.lastAt)}';
    final details = [if (s.artist != null) s.artist!, '${s.plays}×', if (when.isNotEmpty) when].join(' · ');
    return ListTile(
      selected: selected,
      selectedTileColor: c.tint.withValues(alpha: .08),
      leading: Checkbox(value: selected, onChanged: (_) => onTap()),
      title: Text(s.title, maxLines: 1, overflow: TextOverflow.ellipsis),
      subtitle: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Text(details, maxLines: 1, overflow: TextOverflow.ellipsis),
          if (s.phase != null) ...[const SizedBox(height: 4), Pill(s.phase!)],
        ],
      ),
      trailing: Row(
        mainAxisSize: MainAxisSize.min,
        children: [
          if (s.liked) Icon(Icons.favorite, size: 16, color: c.tintText, semanticLabel: 'Like'),
          IconButton(
            tooltip: 'In YouTube Music öffnen',
            icon: const Icon(Icons.open_in_new, size: 18),
            onPressed: () => launchUrl(s.url, mode: LaunchMode.externalApplication),
          ),
        ],
      ),
      onTap: onTap,
    );
  }
}

/// A chip that opens a menu of choices.
class _MenuChip<T> extends StatelessWidget {
  final String label;
  final bool active;
  final IconData icon;
  final Map<T, String> items;
  final ValueChanged<T> onSelected;
  const _MenuChip({
    required this.label,
    required this.active,
    required this.icon,
    required this.items,
    required this.onSelected,
  });

  @override
  Widget build(BuildContext context) {
    return MenuAnchor(
      menuChildren: [
        for (final e in items.entries) MenuItemButton(onPressed: () => onSelected(e.key), child: Text(e.value)),
      ],
      builder: (context, controller, _) => FilterChip(
        avatar: Icon(icon, size: 18),
        label: Row(
          mainAxisSize: MainAxisSize.min,
          children: [
            ConstrainedBox(
              constraints: const BoxConstraints(maxWidth: 160),
              child: Text(label, maxLines: 1, overflow: TextOverflow.ellipsis),
            ),
            const Icon(Icons.arrow_drop_down, size: 18),
          ],
        ),
        selected: active,
        showCheckmark: false,
        onSelected: (_) => controller.isOpen ? controller.close() : controller.open(),
      ),
    );
  }
}

class _SelectionBar extends StatelessWidget {
  final int count;
  final VoidCallback onClear;
  final VoidCallback onCreate;
  const _SelectionBar({required this.count, required this.onClear, required this.onCreate});

  @override
  Widget build(BuildContext context) {
    final c = context.c;
    return Material(
      color: c.card,
      elevation: 3,
      child: SafeArea(
        top: false,
        child: Padding(
          padding: const EdgeInsets.fromLTRB(16, 10, 16, 10),
          child: Row(
            children: [
              IconButton(tooltip: 'Auswahl aufheben', icon: const Icon(Icons.close), onPressed: onClear),
              const SizedBox(width: 4),
              Expanded(child: Text('$count ${count == 1 ? 'Song' : 'Songs'} gewählt', style: context.t.bodyLarge)),
              FilledButton.icon(
                onPressed: onCreate,
                icon: const Icon(Icons.playlist_add),
                label: const Text('Mix erstellen'),
              ),
            ],
          ),
        ),
      ),
    );
  }
}
