import java.io.*;
import java.nio.charset.StandardCharsets;
import java.nio.file.*;
import java.sql.*;
import java.util.*;

/**
 * Small command-line bridge to the ETK Lokal Transbase database (JDBC).
 *
 *   java -cp tbjdbc.jar TbTool.java [--url URL] tables
 *   java -cp tbjdbc.jar TbTool.java [--url URL] query "SELECT ..."
 *   java -cp tbjdbc.jar TbTool.java [--url URL] dump OUTDIR TABLE [TABLE...]
 *
 * dump writes OUTDIR/TABLE.jsonl: first line {"columns":[...],"types":[...]},
 * then one JSON array per row. BLOB/binary columns are written as base64.
 */
public class TbTool {
    static String url = "jdbc:transbase://localhost:2024/etk_publ";
    static String user = "tbadmin";
    static String password = null;
    static int maxRows = 50;

    /** ETK keeps the DB password in its own code; read it from the ETK classes on the classpath. */
    static String etkPassword() {
        try {
            return (String) Class.forName("webetk.fix.Constants").getField("TRANSBASE_PASSWORD").get(null);
        } catch (Throwable t) {
            System.err.println("could not read webetk.fix.Constants.TRANSBASE_PASSWORD (" + t + "); using empty password");
            return "";
        }
    }

    public static void main(String[] args) throws Exception {
        List<String> a = new ArrayList<>(Arrays.asList(args));
        while (!a.isEmpty() && a.get(0).startsWith("--")) {
            String opt = a.remove(0);
            if (opt.equals("--url")) url = a.remove(0);
            else if (opt.equals("--user")) user = a.remove(0);
            else if (opt.equals("--password")) password = a.remove(0);
            else if (opt.equals("--max")) maxRows = Integer.parseInt(a.remove(0));
            else throw new IllegalArgumentException(opt);
        }
        if (a.isEmpty()) { System.err.println("usage: tables | query SQL | dump OUTDIR TABLE..."); System.exit(2); }
        Class.forName("transbase.jdbc.Driver");
        if (password == null) password = etkPassword();
        try (Connection c = DriverManager.getConnection(url, user, password)) {
            c.setReadOnly(true);
            String cmd = a.remove(0);
            switch (cmd) {
                case "tables": tables(c); break;
                case "schema": schema(c, a.isEmpty() ? "%" : a.get(0)); break;
                case "query": query(c, String.join(" ", a)); break;
                case "stream": stream(c, a.get(0), a.size() > 1 ? a.get(1) : "*"); break;
                case "images": images(c, Paths.get(a.get(0)), a.size() > 1 ? a.get(1) : "Z"); break;
                case "dump": {
                    Path out = Paths.get(a.remove(0));
                    Files.createDirectories(out);
                    for (String t : a) dump(c, t, out.resolve(t.toLowerCase() + ".jsonl"));
                    break;
                }
                default: throw new IllegalArgumentException(cmd);
            }
        }
    }

    static void tables(Connection c) throws SQLException {
        DatabaseMetaData md = c.getMetaData();
        System.out.println("# " + md.getDatabaseProductName() + " " + md.getDatabaseProductVersion());
        try (ResultSet rs = md.getTables(null, null, "%", null)) {
            while (rs.next()) {
                System.out.println(rs.getString("TABLE_SCHEM") + "\t" + rs.getString("TABLE_NAME") + "\t" + rs.getString("TABLE_TYPE"));
            }
        }
    }

    /** Every user table with its row count, columns (name type(size)) and primary key. */
    static void schema(Connection c, String pattern) throws SQLException {
        DatabaseMetaData md = c.getMetaData();
        List<String> names = new ArrayList<>();
        try (ResultSet rs = md.getTables(null, null, pattern, new String[]{"TABLE"})) {
            while (rs.next()) names.add(rs.getString("TABLE_NAME"));
        }
        for (String t : names) {
            long count;
            try (Statement st = c.createStatement(); ResultSet rs = st.executeQuery("SELECT COUNT(*) FROM " + t)) {
                rs.next(); count = rs.getLong(1);
            }
            StringBuilder cols = new StringBuilder();
            try (ResultSet rs = md.getColumns(null, null, t, "%")) {
                while (rs.next()) {
                    if (cols.length() > 0) cols.append(", ");
                    cols.append(rs.getString("COLUMN_NAME")).append(' ').append(rs.getString("TYPE_NAME"));
                    int size = rs.getInt("COLUMN_SIZE");
                    if (size > 0) cols.append('(').append(size).append(')');
                }
            }
            StringBuilder pk = new StringBuilder();
            try (ResultSet rs = md.getPrimaryKeys(null, null, t)) {
                while (rs.next()) { if (pk.length() > 0) pk.append(','); pk.append(rs.getString("COLUMN_NAME")); }
            } catch (SQLException e) { pk.append('?'); }
            System.out.println(t + "\t" + count + "\tPK(" + pk + ")\t" + cols);
        }
    }

    static void query(Connection c, String sql) throws SQLException {
        try (Statement st = c.createStatement()) {
          st.setMaxRows(maxRows);
          try (ResultSet rs = st.executeQuery(sql)) {
            ResultSetMetaData m = rs.getMetaData();
            int n = m.getColumnCount();
            StringBuilder h = new StringBuilder();
            for (int i = 1; i <= n; i++) h.append(i > 1 ? "\t" : "").append(m.getColumnName(i)).append(":").append(m.getColumnTypeName(i));
            System.out.println(h);
            int rows = 0;
            while (rs.next()) {
                StringBuilder sb = new StringBuilder();
                for (int i = 1; i <= n; i++) {
                    Object o = rs.getObject(i);
                    String s;
                    if (o instanceof byte[]) s = "<" + ((byte[]) o).length + " bytes>";
                    else if (o instanceof Blob) s = "<blob " + ((Blob) o).length() + " bytes>";
                    else s = String.valueOf(o);
                    sb.append(i > 1 ? "\t" : "").append(s);
                }
                System.out.println(sb);
                rows++;
            }
            System.err.println("(" + rows + " rows)");
          }
        }
    }

    /**
     * Streams a whole table to stdout as JSON lines for build_db.py:
     * line 1 = {"table","columns","types","pk"} (pk in key order), then one JSON array per row.
     * CHAR/VARCHAR values have their trailing blanks removed.
     */
    static void stream(Connection c, String table, String select) throws Exception {
        DatabaseMetaData md = c.getMetaData();
        TreeMap<Integer, String> pkSeq = new TreeMap<>();
        try (ResultSet rs = md.getPrimaryKeys(null, null, table)) {
            while (rs.next()) pkSeq.put(rs.getInt("KEY_SEQ"), rs.getString("COLUMN_NAME").toLowerCase());
        }
        long t0 = System.currentTimeMillis(), rows = 0;
        Writer w = new BufferedWriter(new OutputStreamWriter(new FileOutputStream(FileDescriptor.out), StandardCharsets.UTF_8), 1 << 20);
        try (Statement st = c.createStatement(); ResultSet rs = st.executeQuery("SELECT " + select + " FROM " + table)) {
            ResultSetMetaData m = rs.getMetaData();
            int n = m.getColumnCount();
            StringBuilder h = new StringBuilder("{\"table\":");
            jsonStr(h, table.toLowerCase());
            h.append(",\"columns\":[");
            for (int i = 1; i <= n; i++) { if (i > 1) h.append(','); jsonStr(h, m.getColumnName(i).toLowerCase()); }
            h.append("],\"types\":[");
            for (int i = 1; i <= n; i++) { if (i > 1) h.append(','); jsonStr(h, m.getColumnTypeName(i)); }
            h.append("],\"pk\":[");
            int k = 0;
            for (String p : pkSeq.values()) { if (k++ > 0) h.append(','); jsonStr(h, p); }
            h.append("]}\n");
            w.write(h.toString());
            int[] types = new int[n + 1];
            for (int i = 1; i <= n; i++) types[i] = m.getColumnType(i);
            StringBuilder sb = new StringBuilder();
            while (rs.next()) {
                sb.setLength(0);
                sb.append('[');
                for (int i = 1; i <= n; i++) {
                    if (i > 1) sb.append(',');
                    if (types[i] == Types.CHAR || types[i] == Types.VARCHAR) {
                        String s = rs.getString(i);
                        if (s == null) sb.append("null"); else jsonStr(sb, rtrim(s));
                    } else {
                        value(sb, rs, i, types[i]);
                    }
                }
                sb.append("]\n");
                w.write(sb.toString());
                rows++;
            }
        }
        w.flush();
        System.err.println(table + ": " + rows + " rows streamed in " + (System.currentTimeMillis() - t0) / 1000.0 + "s");
    }

    static String rtrim(String s) {
        int e = s.length();
        while (e > 0 && s.charAt(e - 1) == ' ') e--;
        return s.substring(0, e);
    }

    /** Writes the w_grafik images of one kind (Z = diagram drawings, T = thumbnails) to OUTDIR/<grafikid>.<ext>. */
    static void images(Connection c, Path out, String art) throws Exception {
        Files.createDirectories(out);
        long t0 = System.currentTimeMillis(), n = 0, skipped = 0, bytes = 0;
        try (PreparedStatement ps = c.prepareStatement(
                "SELECT grafik_grafikid, grafik_format, grafik_blob FROM w_grafik WHERE grafik_art = ?")) {
            ps.setString(1, art);
            try (ResultSet rs = ps.executeQuery()) {
                while (rs.next()) {
                    int id = rs.getInt(1);
                    String ext = rs.getString(2).trim().toLowerCase();
                    Path f = out.resolve(id + "." + ext);
                    if (Files.exists(f) && Files.size(f) > 0) { skipped++; continue; }
                    byte[] b = rs.getBytes(3);
                    if (b == null) continue;
                    Path tmp = out.resolve(id + "." + ext + ".part");
                    Files.write(tmp, b);
                    Files.move(tmp, f, StandardCopyOption.REPLACE_EXISTING);
                    bytes += b.length;
                    if (++n % 2000 == 0) System.err.println("  images: " + n + " written (" + bytes / (1 << 20) + " MB)");
                }
            }
        }
        System.err.println("images: " + n + " written, " + skipped + " already present, " + bytes / (1 << 20) + " MB in "
                + (System.currentTimeMillis() - t0) / 1000.0 + "s");
    }

    static void dump(Connection c, String table, Path file) throws Exception {
        long t0 = System.currentTimeMillis();
        long rows = 0;
        try (Statement st = c.createStatement();
             ResultSet rs = st.executeQuery("SELECT * FROM " + table);
             Writer w = new BufferedWriter(new OutputStreamWriter(Files.newOutputStream(file), StandardCharsets.UTF_8), 1 << 20)) {
            ResultSetMetaData m = rs.getMetaData();
            int n = m.getColumnCount();
            StringBuilder h = new StringBuilder("{\"columns\":[");
            for (int i = 1; i <= n; i++) { if (i > 1) h.append(','); jsonStr(h, m.getColumnName(i).toLowerCase()); }
            h.append("],\"types\":[");
            for (int i = 1; i <= n; i++) { if (i > 1) h.append(','); jsonStr(h, m.getColumnTypeName(i)); }
            h.append("]}\n");
            w.write(h.toString());
            int[] types = new int[n + 1];
            for (int i = 1; i <= n; i++) types[i] = m.getColumnType(i);
            StringBuilder sb = new StringBuilder();
            while (rs.next()) {
                sb.setLength(0);
                sb.append('[');
                for (int i = 1; i <= n; i++) {
                    if (i > 1) sb.append(',');
                    value(sb, rs, i, types[i]);
                }
                sb.append("]\n");
                w.write(sb.toString());
                if (++rows % 500000 == 0) System.err.println("  " + table + ": " + rows + " rows...");
            }
        }
        System.err.println(table + ": " + rows + " rows in " + (System.currentTimeMillis() - t0) / 1000.0 + "s");
    }

    static void value(StringBuilder sb, ResultSet rs, int i, int type) throws SQLException {
        switch (type) {
            case Types.BLOB: case Types.BINARY: case Types.VARBINARY: case Types.LONGVARBINARY: {
                byte[] b = rs.getBytes(i);
                if (b == null) sb.append("null");
                else { sb.append("{\"b64\":\""); sb.append(Base64.getEncoder().encodeToString(b)); sb.append("\"}"); }
                return;
            }
            case Types.TINYINT: case Types.SMALLINT: case Types.INTEGER: case Types.BIGINT: {
                long v = rs.getLong(i);
                if (rs.wasNull()) sb.append("null"); else sb.append(v);
                return;
            }
            case Types.FLOAT: case Types.REAL: case Types.DOUBLE: case Types.NUMERIC: case Types.DECIMAL: {
                java.math.BigDecimal v = rs.getBigDecimal(i);
                if (v == null) sb.append("null"); else sb.append(v.toPlainString());
                return;
            }
            default: {
                String s = rs.getString(i);
                if (s == null) sb.append("null"); else jsonStr(sb, s);
            }
        }
    }

    static void jsonStr(StringBuilder sb, String s) {
        sb.append('"');
        for (int k = 0; k < s.length(); k++) {
            char ch = s.charAt(k);
            switch (ch) {
                case '"': sb.append("\\\""); break;
                case '\\': sb.append("\\\\"); break;
                case '\n': sb.append("\\n"); break;
                case '\r': sb.append("\\r"); break;
                case '\t': sb.append("\\t"); break;
                default:
                    if (ch < 0x20) sb.append(String.format("\\u%04x", (int) ch));
                    else sb.append(ch);
            }
        }
        sb.append('"');
    }
}
