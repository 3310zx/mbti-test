/* 护照风分享卡：1080×680 canvas（DPR 2），无外部依赖 */
(function () {
  var holder = null;
  function getCanvas() {
    if (!holder) holder = document.createElement("canvas");
    holder.id = "passportCanvas";
    return holder;
  }
  window.PassportCard = {
    draw: function (d) { return drawPassport(d); },
    render: function (d) { return drawPassport(d || window.__shareData).toDataURL("image/png"); },
    download: function (d) {
      var url = drawPassport(d || window.__shareData).toDataURL("image/png");
      var iso = ((d || window.__shareData).countries[0].iso3 || "WTL").toLowerCase();
      var a = document.createElement("a");
      a.href = url; a.download = "passport-" + iso + ".png";
      document.body.appendChild(a); a.click(); document.body.removeChild(a);
    }
  };

  function drawPassport(d) {
    var W = 1080, H = 680, DPR = 2;
    var cvs = getCanvas();
    cvs.width = W * DPR; cvs.height = H * DPR;
    var g = cvs.getContext("2d");
    g.setTransform(DPR, 0, 0, DPR, 0, 0);
    var FONT = '"Space Grotesk","PingFang SC","Hiragino Sans GB","Microsoft YaHei",-apple-system,sans-serif';
    var MONO = '"Space Grotesk","SF Mono",ui-monospace,Menlo,Consolas,monospace';
    var INK = "#111111", MUT = "#6E6E68", RULE = "#D9D9D3", TRACK = "#E8E8E2", ORANGE = "#FF6B35";
    var c1 = d.countries[0], c2 = d.countries[1], c3 = d.countries[2];
    var date = (d.date || "").replace(/-/g, ".");
    var dateRaw = (d.date || "").replace(/-/g, "");
    var dims = (d.dims || []).slice(0, 6);
    var topWeight = d.topDim && typeof d.topDim.weight === "number" ? d.topDim.weight : 1;

    function zpad(s, n) { s = String(s); while (s.length < n) s = "0" + s; return s; }
    function pad(s, n) { s = String(s); while (s.length < n) s += "<"; return s.slice(0, n); }
    function ls(txt, x, y, sp, align) {
      txt = String(txt);
      var chars = txt.split(""), ws = [], total = 0, i;
      for (i = 0; i < chars.length; i++) {
        ws.push(g.measureText(chars[i]).width);
        total += ws[i] + (i < chars.length - 1 ? sp : 0);
      }
      var sx = align === "right" ? x - total : (align === "center" ? x - total / 2 : x);
      g.textAlign = "left";
      for (i = 0; i < chars.length; i++) { g.fillText(chars[i], sx, y); sx += ws[i] + sp; }
      return total;
    }
    /* 机读区按字符栅格居中排布，做到真正等距、左右齐边 */
    function mrz(txt, x, y, cell, size) {
      var i, t, w;
      g.textAlign = "center";
      for (i = 0; i < txt.length; i++) {
        t = txt.charAt(i);
        if (t === "<") {
          g.fillRect(x + i * cell + cell * 0.5 - size * 0.16, y - size * 0.26, size * 0.32, size * 0.32);
        } else {
          g.fillText(t, x + i * cell + cell / 2, y);
        }
      }
      g.textAlign = "left";
    }
    function badge(txt, x, y, h, mono, size) {
      g.font = (mono ? "" : "500 ") + size + "px " + (mono ? MONO : FONT);
      var tw = g.measureText(txt).width, pw = 11, w = tw + pw * 2;
      g.fillStyle = "rgba(255,255,255,0.72)";
      g.fillRect(x, y, w, h);
      g.strokeStyle = INK; g.lineWidth = 1;
      g.strokeRect(x + 0.5, y + 0.5, w - 1, h - 1);
      g.fillStyle = INK;
      g.fillText(txt, x + pw, y + h / 2 + size * 0.36);
      return w;
    }
    function corner(cx, cy, dx, dy) {
      g.strokeStyle = INK; g.lineWidth = 2;
      g.beginPath();
      g.moveTo(cx, cy + dy * 26);
      g.lineTo(cx, cy);
      g.lineTo(cx + dx * 26, cy);
      g.stroke();
      g.strokeStyle = "rgba(17,17,17,0.35)"; g.lineWidth = 1;
      g.beginPath();
      g.moveTo(cx + dx * 10, cy + dy * 34);
      g.lineTo(cx + dx * 34, cy + dy * 34);
      g.stroke();
    }

    /* 底纸 + 经纬网格 */
    g.fillStyle = "#F7F7F5"; g.fillRect(0, 0, W, H);
    g.strokeStyle = "rgba(17,17,17,0.055)"; g.lineWidth = 1;
    var x, y;
    for (x = 0; x < W; x += 36) { g.beginPath(); g.moveTo(x + .5, 0); g.lineTo(x + .5, H); g.stroke(); }
    for (y = 0; y < H; y += 36) { g.beginPath(); g.moveTo(0, y + .5); g.lineTo(W, y + .5); g.stroke(); }

    /* 双层边框 + 四角档案角标 */
    g.strokeStyle = INK; g.lineWidth = 2; g.strokeRect(22, 22, W - 44, H - 44);
    g.lineWidth = 1; g.strokeRect(32, 32, W - 64, H - 64);
    corner(22, 22, 1, 1); corner(W - 22, 22, -1, 1);
    corner(22, H - 22, 1, -1); corner(W - 22, H - 22, -1, -1);

    /* ===== 眉栏：PASSPORT + 编号 / 签发机构 / 签发日 ===== */
    g.textBaseline = "alphabetic";
    g.fillStyle = INK; g.font = "600 17px " + MONO;
    ls("PASSPORT", 62, 64, 3.4);
    g.fillStyle = RULE; g.fillRect(196, 46, 1, 22);
    g.font = "10px " + FONT; g.fillStyle = MUT;
    ls("护照 · 国家档案", 208, 64, 1.4);

    g.fillStyle = RULE; g.fillRect(700, 40, 1, 42); g.fillRect(902, 40, 1, 42);

    g.font = "9px " + MONO; g.fillStyle = MUT;
    ls("PASSPORT NO.", 520, 50, 1.5);
    ls("AUTHORITY", 716, 50, 1.5);
    ls("ISSUED", 1018, 50, 1.5, "right");

    var passNo = "GEO-" + c1.iso3 + "-" + dateRaw.slice(2, 6) + "-01";
    g.font = "600 13px " + MONO; g.fillStyle = INK;
    ls(passNo, 520, 76, 1.2);
    g.font = "12px " + MONO;
    ls("LIFE GEOGRAPHY ARCHIVE", 716, 76, 0.6);
    g.font = "600 13px " + MONO;
    ls(date, 1018, 76, 1.2, "right");

    g.fillStyle = INK; g.fillRect(62, 95, 64, 2);
    g.fillStyle = RULE; g.fillRect(62, 96, 956, 1);

    /* ===== 主体：国家名 + 徽章 + 匹配分 ===== */
    g.font = "10px " + MONO; g.fillStyle = MUT;
    ls("DESTINATION · 首选国家", 62, 132, 2);

    g.font = "600 76px " + FONT; g.fillStyle = INK;
    g.fillText(c1.zh, 62, 214);

    var by = 234, bh = 26, bx = 62, bw;
    bw = badge(c1.iso3, bx, by, bh, true, 11); bx += bw + 10;
    bw = badge("NO. 01 / 55", bx, by, bh, true, 11); bx += bw + 10;
    bw = badge("最在意 · " + (d.topDim ? d.topDim.zh : "综合均衡") + " " + topWeight.toFixed(1) + "×", bx, by, bh, false, 11); bx += bw + 10;
    var runner = [];
    if (c2) runner.push(c2.zh + " " + c2.score.toFixed(1));
    if (c3) runner.push(c3.zh + " " + c3.score.toFixed(1));
    if (runner.length) badge("其后 · " + runner.join("  "), bx, by, bh, false, 11);

    g.font = "10px " + MONO; g.fillStyle = MUT;
    ls("MATCH SCORE", 1018, 132, 2, "right");
    g.font = "600 66px " + MONO; g.fillStyle = INK;
    ls(String(Number(c1.score).toFixed(1)), 1018, 204, 1, "right");
    g.font = "10px " + FONT; g.fillStyle = MUT;
    ls("六维加权 · 满分 100", 1018, 226, 1, "right");
    g.fillStyle = TRACK; g.fillRect(720, 240, 298, 7);
    g.fillStyle = INK; g.fillRect(720, 240, 298 * Math.max(0, Math.min(1, c1.score / 100)), 7);

    g.fillStyle = RULE; g.fillRect(62, 282, 956, 1);

    /* ===== 六维条形图（左） ===== */
    g.font = "10px " + MONO; g.fillStyle = MUT;
    ls("SIX DIMENSIONS · 六维评分", 62, 308, 2);
    ls("0 — 100", 1018, 308, 1, "right");

    var barX = 168, barW = 432, rowTop = 326, rowStep = 26;
    dims.forEach(function (dm, i) {
      var top = rowTop + i * rowStep;
      var v = Math.max(0, Math.min(100, dm.s || 0));
      g.font = "12px " + FONT; g.fillStyle = "#2C2C29";
      g.fillText(dm.zh, 62, top + 10);
      g.fillStyle = TRACK; g.fillRect(barX, top + 2, barW, 7);
      g.fillStyle = i === 0 ? ORANGE : INK;
      g.fillRect(barX, top + 2, barW * v / 100, 7);
      g.fillStyle = MUT; g.font = "11px " + MONO;
      g.textAlign = "right";
      g.fillText(String(Math.round(v)), barX + barW + 14, top + 10);
      g.textAlign = "left";
    });

    /* ===== 右侧：橙色印章 + 维度摘要小块 ===== */
    g.save();
    g.translate(742, 396); g.rotate(-0.15);
    g.strokeStyle = ORANGE; g.lineWidth = 3;
    g.beginPath(); g.arc(0, 0, 60, 0, Math.PI * 2); g.stroke();
    g.lineWidth = 1;
    g.beginPath(); g.arc(0, 0, 51, 0, Math.PI * 2); g.stroke();
    g.fillStyle = ORANGE;
    g.font = "600 12px " + MONO;
    ls("APPROVED", 0, -12, 1.8, "center");
    g.font = "9px " + MONO;
    ls("ISSUED " + date, 0, 8, 0.6, "center");
    g.font = "8px " + MONO;
    ls("GEO-55 · WTL", 0, 26, 1.4, "center");
    g.beginPath();
    for (var si = 0; si < 10; si++) {
      var ang = -Math.PI / 2 + si * Math.PI / 5, rr = si % 2 ? 4.4 : 10.5;
      si ? g.lineTo(Math.cos(ang) * rr, -40 + Math.sin(ang) * rr) : g.moveTo(Math.cos(ang) * rr, -40 + Math.sin(ang) * rr);
    }
    g.closePath(); g.fill();
    g.restore();

    var sumX = 830, sumY = 330, sumW = 188, sumH = 136;
    g.fillStyle = "rgba(255,255,255,0.62)";
    g.fillRect(sumX, sumY, sumW, sumH);
    g.strokeStyle = RULE; g.lineWidth = 1;
    g.strokeRect(sumX + 0.5, sumY + 0.5, sumW - 1, sumH - 1);
    g.fillStyle = INK; g.fillRect(sumX, sumY, 3, sumH);

    g.font = "8.5px " + MONO; g.fillStyle = MUT;
    ls("DIM SUMMARY", sumX + 14, sumY + 22, 1.4);
    g.font = "9px " + FONT;
    g.fillText("维度摘要", sumX + 14, sumY + 38);

    var peak = null, dip = null, sum = 0, cnt = 0;
    dims.forEach(function (dm) {
      var v = dm.s || 0;
      if (!peak || v > peak.s) peak = { zh: dm.zh, s: v };
      if (!dip || v < dip.s) dip = { zh: dm.zh, s: v };
      sum += v; cnt++;
    });
    var rows = [
      ["PEAK", peak ? peak.zh : "—", peak ? Math.round(peak.s) : 0],
      ["DIP", dip ? dip.zh : "—", dip ? Math.round(dip.s) : 0],
      ["AVG", "六维均值", cnt ? Math.round(sum / cnt) : 0]
    ];
    rows.forEach(function (r, i) {
      var ry = sumY + 68 + i * 26;
      g.font = "8.5px " + MONO; g.fillStyle = MUT;
      ls(r[0], sumX + 14, ry, 1.2);
      g.font = "11px " + FONT; g.fillStyle = INK;
      g.fillText(r[1], sumX + 52, ry);
      g.font = "600 11px " + MONO;
      g.textAlign = "right";
      g.fillText(String(r[2]), sumX + sumW - 14, ry);
      g.textAlign = "left";
    });

    /* ===== 机读区 ===== */
    g.strokeStyle = INK; g.lineWidth = 1; g.setLineDash([8, 7]);
    g.beginPath(); g.moveTo(62, 490.5); g.lineTo(1018, 490.5); g.stroke();
    g.setLineDash([]);

    g.font = "8.5px " + MONO; g.fillStyle = MUT;
    ls("MACHINE READABLE ZONE · 机读区", 62, 512, 1.6);
    ls("2 × 44", 1018, 512, 1.2, "right");

    var dimCodes = ["CO", "IN", "SA", "HE", "NA", "SO"];
    var dimStr = dims.map(function (dm, i) {
      return dimCodes[i] + zpad(Math.round(Math.max(0, Math.min(100, dm.s || 0))), 2);
    }).join("");
    var scoreDigits = zpad(Math.round(c1.score * 10), 3);
    var mrz1 = pad("P<GEO" + c1.iso3 + "<<" + "LIFE<GEOGRAPHY<ARCHIVE", 44);
    var mrz2 = pad("GEO55" + dateRaw + "S" + scoreDigits + dimStr, 43) + String(Math.round(c1.score) % 10);

    g.fillStyle = INK; g.font = "20px " + MONO;
    mrz(mrz1, 62, 544, 956 / 44, 20);
    mrz(mrz2, 62, 576, 956 / 44, 20);

    /* ===== 页脚 ===== */
    g.font = "9.5px " + MONO; g.fillStyle = MUT;
    g.fillText(d.url || "3310zx.github.io/mbti-test/country/", 62, 620);
    g.textAlign = "right";
    g.fillText("DATA: WORLD BANK OPEN DATA (CC BY 4.0)", 1018, 620);
    g.textAlign = "left";
    return cvs;
  }
})();
