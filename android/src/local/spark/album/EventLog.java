package local.spark.album;

import java.util.*;
import java.util.concurrent.TimeUnit;

/** Per-process, bounded notification journal. Never hold its lock across MediaStore I/O. */
final class EventLog {
    static final int LIMIT = 256;
    private final ArrayDeque<Change> journal = new ArrayDeque<>();
    private final LinkedHashMap<String, Mark> cursors = new LinkedHashMap<>();
    private long sequence, floor;
    private boolean closed;

    private static final class Change {
        final long seq, id;
        final boolean deleted;
        Change(long seq, long id, boolean deleted) {
            this.seq = seq;
            this.id = id;
            this.deleted = deleted;
        }
    }

    private static final class Mark {
        final long seq, generation;
        final String version;
        Mark(long seq, String version, long generation) {
            this.seq = seq;
            this.version = version;
            this.generation = generation;
        }
    }

    static final class Page {
        final long end;
        private final Mark start;
        final Set<Long> ids = new LinkedHashSet<>(), deletes = new LinkedHashSet<>();
        Page(long end, Mark start) { this.end = end; this.start = start; }
        boolean reset(String version, long generation) {
            return start == null || version == null || !version.equals(start.version) || generation < start.generation;
        }
        long since() { return start.generation; }
        boolean signaled() { return start.seq != end; }
    }

    synchronized long position() { return sequence; }

    synchronized String checkpoint(long seq, String version, long generation) {
        // Random handles cannot be mistaken for a mark from a previous service instance.
        String token = UUID.randomUUID().toString();
        cursors.put(token, new Mark(seq, version, generation));
        if (cursors.size() > LIMIT) cursors.remove(cursors.keySet().iterator().next());
        return token;
    }

    synchronized void changed(Collection<Long> ids, boolean deleted) {
        sequence++;
        if (ids.size() > LIMIT) {
            floor = sequence;
            journal.clear();
        } else {
            for (long id : ids) {
                if (journal.size() == LIMIT) floor = journal.removeFirst().seq;
                journal.addLast(new Change(sequence, id, deleted));
            }
        }
        notifyAll();
    }

    synchronized Page await(String cursor, long millis) throws InterruptedException {
        Mark start = cursors.get(cursor);
        long until = System.nanoTime() + TimeUnit.MILLISECONDS.toNanos(millis);
        while (!closed && start != null && start.seq == sequence) {
            long remaining = until - System.nanoTime();
            if (remaining <= 0) break;
            TimeUnit.NANOSECONDS.timedWait(this, remaining);
        }
        if (closed || start == null || start.seq < floor) return new Page(sequence, null);
        Page page = new Page(sequence, start);
        for (Change c : journal) {
            if (c.seq <= start.seq) continue;
            page.ids.add(c.id);
            if (c.deleted) page.deletes.add(c.id);
        }
        return page;
    }

    synchronized void close() { closed = true; notifyAll(); }
}
