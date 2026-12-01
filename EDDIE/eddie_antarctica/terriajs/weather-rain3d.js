// Falling rain over the Alzette twin (eddie_weather, Lagloire, 2026-11-28).
//
// Rain falls from the sky over each 1 km cell, with as many drops as rain in that hour (mm/h): the
// ASTA stations' 1 km map for their last 366 days, the model rain (ERA5) of each sub-catchment for
// older hours, said so in the note (2026-11-30). A dry cell gets none, heavy rain gets a dense
// curtain under a darker cloud. It follows the twin: shown with the rain layer, in the 3D map only;
// With the timeline at the present it shows the newest measured hour; otherwise it follows the timeline (the hours blend smoothly, each
// hour shown exactly at its middle, as the 2D map shows it). Heights are not to scale.
//
// Data: GET <backend>/weather/map/cells.json (eddie_weather), the same numbers as the 2D rain map.
// Drawn as two Cesium primitives (the drops as lines, the clouds as soft squares); the fall itself
// is animated in the shader, so thousands of drops cost no work per frame on the page.
//
// Separate from water-level-control.js: it only reads window.AlzetteTwin and adds a line to the
// Rain panel. $BACKEND_URL is filled in by entrypoint.sh.
(function () {
  "use strict";

  if (window.EddieRain3D) {
    return;
  }

  var BACKEND_URL = "$BACKEND_URL";
  var CLOUD_M = 2500; // cloud base above the ground (m; exaggerated, as in the prototype)
  var DROPS_PER_MM = 26; // drops per 1 km cell per mm/h (as in the prototype)
  var MAX_DROPS = 60000;
  var MIN_MM = 0.1; // the legend's "dry" limit
  var DEFAULT_GROUND_M = 300; // ellipsoid height of the basin when the terrain is not loaded yet
  var LIVE_HOURS = 3;
  var LIVE_REFRESH_MS = 5 * 60 * 1000;
  var RETRY_MS = 60 * 1000;
  var WMO = [ // WMO-No. 8 intensity classes, as the 2D legend
    [50, "extreme"], [10, "heavy"], [2.5, "moderate"], [0.5, "light"], [0.1, "very light"]
  ];
  var REDUCED = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  var enabled = true;
  try {
    enabled = window.localStorage.getItem("eddie-rain3d") !== "off";
  } catch (e) {
    enabled = true;
  }

  // ---------------------------------------------------------------------------------------------
  // Terria and the Cesium classes (Terria bundles Cesium without a global; same lookup as
  // water-level-control.js: by the classes' own members, the bundle being minified).
  // ---------------------------------------------------------------------------------------------
  var terria = null;
  var cesiumApi = null;

  function findTerria() {
    if (terria) {
      return terria;
    }
    var nodes = document.querySelectorAll("body *");
    for (var i = 0; i < nodes.length && !terria; i++) {
      var key = Object.keys(nodes[i]).find(function (k) {
        return k.indexOf("__reactInternalInstance$") === 0 || k.indexOf("__reactFiber$") === 0;
      });
      for (var fiber = key && nodes[i][key]; fiber && !terria; fiber = fiber["return"]) {
        var props = fiber.memoizedProps;
        if (props && props.terria && props.terria.timelineClock) {
          terria = props.terria;
        } else if (props && props.viewState && props.viewState.terria) {
          terria = props.viewState.terria;
        }
      }
    }
    return terria;
  }

  function cesiumClasses() {
    if (cesiumApi) {
      return cesiumApi;
    }
    if (window.Cesium && window.Cesium.Primitive) {
      cesiumApi = window.Cesium;
      return cesiumApi;
    }
    var chunks = window.webpackChunkterriajs_map;
    if (!chunks) {
      return null;
    }
    var require = null;
    chunks.push([["eddie-rain3d-" + Date.now()], {}, function (r) { require = r; }]);
    if (!require || !require.m) {
      return null;
    }
    var wanted = {
      Material: ["WaterType", function (v) { return typeof v === "function" && v.WaterType && v.fromType; }],
      Primitive: ["getGeometryInstanceAttributes", function (v) {
        return typeof v === "function" && v.prototype && v.prototype.getGeometryInstanceAttributes &&
          v.prototype.update && !v.isSupported && !v.initializeTerrainHeights;
      }],
      GeometryInstance: ["westHemisphereGeometry", function (v) {
        var source = typeof v === "function" ? Function.prototype.toString.call(v) : "";
        return source.indexOf("westHemisphereGeometry") >= 0 && source.indexOf("modelMatrix") >= 0 &&
          !(v.prototype && v.prototype.update);
      }],
      Geometry: ["computeNumberOfVertices", function (v) { return typeof v === "function" && v.computeNumberOfVertices; }],
      BoundingSphere: ["fromVertices", function (v) { return typeof v === "function" && v.fromVertices && v.fromPoints; }],
      Appearance: ["getDefaultRenderState", function (v) {
        return typeof v === "function" && v.getDefaultRenderState && !v.VERTEX_FORMAT &&
          v.prototype && v.prototype.getFragmentShaderSource;
      }]
    };
    var found = {};
    Object.keys(require.m).forEach(function (id) {
      var source;
      try {
        source = Function.prototype.toString.call(require.m[id]);
      } catch (e) {
        return;
      }
      Object.keys(wanted).forEach(function (name) {
        if (found[name] || source.indexOf(wanted[name][0]) < 0) {
          return;
        }
        var exports;
        try {
          exports = require(id);
        } catch (e) {
          return;
        }
        Object.keys(exports || {}).forEach(function (key) {
          var value;
          try {
            value = exports[key];
          } catch (e) {
            return;
          }
          if (!found[name] && wanted[name][1](value)) {
            found[name] = value;
          }
        });
      });
    });
    if (Object.keys(wanted).every(function (name) { return found[name]; })) {
      cesiumApi = found;
    }
    return cesiumApi;
  }

  // ---------------------------------------------------------------------------------------------
  // Shaders. Each drop is a short line (its streak) that the vertex shader moves down from the cloud
  // to the ground, once per fall; the drops of a cell are ranked by the rain that calls for them, so
  // fewer fall as it eases off. The material's uniforms (the time, the blend between two hours) are
  // shared with the vertex shader under the names Cesium gives them (RAIN3D_TIME, RAIN3D_BLEND are
  // replaced when the primitive is made). Only these two uniforms: one named "opacity" read 0 in
  // Cesium's translucent pass.
  // ---------------------------------------------------------------------------------------------
  // Each drop is a thin band facing the camera (4 corners), so it can be wider than one pixel: the
  // heavier the rain, the longer, wider and brighter the drops (2026-11-30, asked on the twin: with
  // the number of drops alone, light and moderate rain looked the same). For the WMO classes:
  //   very light 0.3 mm/h: ~155 m, 1.2 px | light 1: ~210 m, 1.6 px | moderate 5: ~350 m, 2.5 px |
  //   heavy 20: ~515 m, 3.6 px | extreme 50+: ~630 m, 4 px. Lengths are not to scale, as the heights.
  var DROP_VS = [
    "in vec3 position3DHigh;",
    "in vec3 position3DLow;",
    "in float batchId;",
    "in vec4 dropInfo;", // corner (0, 1 at the head, 2, 3 at the tail), phase, falls per second, rank (mm)
    "in vec3 rainMm;", // the cell's rain in the two hours blended, the fall (m)
    "out float v_alpha;",
    "void main() {",
    "  float mm = mix(rainMm.x, rainMm.y, RAIN3D_BLEND);",
    "  if (dropInfo.w >= mm) {",
    "    gl_Position = vec4(2.0, 2.0, 2.0, 1.0);", // outside the view: not drawn
    "    v_alpha = 0.0;",
    "    return;",
    "  }",
    "  float tail = floor(dropInfo.x / 2.0);",
    "  float side = mod(dropInfo.x, 2.0) * 2.0 - 1.0;",
    "  float size = log2(1.0 + max(mm, 0.0));",
    "  float len = clamp(120.0 + 90.0 * size, 100.0, 650.0);",
    "  float width = clamp(1.0 + 0.6 * size, 1.0, 4.0);",
    "  vec4 base = czm_computePosition();",
    "  vec3 world = position3DHigh + position3DLow;",
    "  vec3 up = normalize(vec3(world.x, world.y, world.z / (1.0 - 6.69437999014e-3)));",
    "  float fall = rainMm.z;",
    "  float head = fall * (1.0 - fract(RAIN3D_TIME * dropInfo.z + dropInfo.y));",
    "  vec4 h = czm_modelViewProjectionRelativeToEye * vec4(base.xyz + up * head, 1.0);",
    "  vec4 t = czm_modelViewProjectionRelativeToEye * vec4(base.xyz + up * min(head + len, fall), 1.0);",
    "  if (h.w <= 0.0 || t.w <= 0.0) {", // behind the camera
    "    gl_Position = vec4(2.0, 2.0, 2.0, 1.0);",
    "    v_alpha = 0.0;",
    "    return;",
    "  }",
    "  vec2 half_view = czm_viewport.zw * 0.5;",
    "  vec2 along = t.xy / t.w * half_view - h.xy / h.w * half_view;",
    "  along = length(along) > 0.0001 ? normalize(along) : vec2(0.0, 1.0);",
    "  vec4 p = tail > 0.5 ? t : h;",
    "  p.xy += vec2(-along.y, along.x) * side * 0.5 * width / half_view * p.w;",
    "  gl_Position = p;",
    "  v_alpha = (0.45 + 0.4 * smoothstep(0.1, 10.0, mm)) * (tail > 0.5 ? 0.1 : 1.0);",
    "}"
  ].join("\n");

  var DROP_FS = [
    "in float v_alpha;",
    "void main() {",
    "  czm_materialInput materialInput;",
    "  materialInput.st = vec2(v_alpha, 0.0);",
    "  materialInput.positionToEyeEC = vec3(0.0, 0.0, 1.0);",
    "  czm_material material = czm_getMaterial(materialInput);",
    "  out_FragColor = vec4(material.diffuse, material.alpha);",
    "}"
  ].join("\n");

  var DROP_MATERIAL = [
    "czm_material czm_getMaterial(czm_materialInput materialInput) {",
    "  czm_material material = czm_getDefaultMaterial(materialInput);",
    // time and blend are used by the vertex shader; named here so Cesium declares them.
    "  material.diffuse = vec3(0.80, 0.89, 0.96) + 0.0 * vec3(time, blend, 0.0);",
    "  material.alpha = materialInput.st.x;",
    "  return material;",
    "}"
  ].join("\n");

  var CLOUD_VS = [
    "in vec3 position3DHigh;",
    "in vec3 position3DLow;",
    "in float batchId;",
    "in vec4 cloudInfo;", // u, v across the square, the cell's rain in the two hours
    "out vec4 v_cloud;",
    "void main() {",
    "  vec4 p = czm_computePosition();",
    "  v_cloud = cloudInfo;",
    "  gl_Position = czm_modelViewProjectionRelativeToEye * p;",
    "}"
  ].join("\n");

  var CLOUD_FS = [
    "in vec4 v_cloud;",
    "void main() {",
    "  czm_materialInput materialInput;",
    "  materialInput.st = v_cloud.xy;",
    "  materialInput.normalEC = vec3(v_cloud.zw, 0.0);",
    "  materialInput.positionToEyeEC = vec3(0.0, 0.0, 1.0);",
    "  czm_material material = czm_getMaterial(materialInput);",
    "  if (material.alpha <= 0.0) {",
    "    discard;",
    "  }",
    "  out_FragColor = vec4(material.diffuse, material.alpha);",
    "}"
  ].join("\n");

  // A soft puff, larger and darker over heavier rain (as in the prototype).
  var CLOUD_MATERIAL = [
    "czm_material czm_getMaterial(czm_materialInput materialInput) {",
    "  czm_material material = czm_getDefaultMaterial(materialInput);",
    "  float mm = mix(materialInput.normalEC.x, materialInput.normalEC.y, blend);",
    "  float radius = clamp(0.55 + 0.6 * sqrt(max(mm, 0.0) / 5.0), 0.55, 1.0);",
    "  float r = length(materialInput.st * 2.0 - 1.0) / radius;",
    "  float shade = 0.82 - min(mm / 6.0, 0.5);",
    "  material.diffuse = vec3(shade, shade * 1.02, shade * 1.06);",
    // Puffs three cells wide overlap into one layer, thicker where it rains harder.
    "  material.alpha = (0.18 + 0.12 * smoothstep(0.5, 10.0, mm)) * (1.0 - smoothstep(0.15, 1.0, r)) *",
    "    smoothstep(0.05, 0.3, mm);",
    "  return material;",
    "}"
  ].join("\n");

  // ---------------------------------------------------------------------------------------------
  // Geometry
  // ---------------------------------------------------------------------------------------------
  var WGS84_A = 6378137.0;
  var WGS84_E2 = 6.69437999014e-3;

  function toEcef(lon, lat, height, out, offset) {
    var lambda = lon * Math.PI / 180, phi = lat * Math.PI / 180;
    var sinPhi = Math.sin(phi), cosPhi = Math.cos(phi);
    var n = WGS84_A / Math.sqrt(1 - WGS84_E2 * sinPhi * sinPhi);
    out[offset] = (n + height) * cosPhi * Math.cos(lambda);
    out[offset + 1] = (n + height) * cosPhi * Math.sin(lambda);
    out[offset + 2] = (n * (1 - WGS84_E2) + height) * sinPhi;
  }

  // A repeatable random number per cell and drop, so a rebuild keeps the drops where they were.
  function random(seed) {
    var x = Math.sin(seed * 12.9898 + 78.233) * 43758.5453;
    return x - Math.floor(x);
  }

  function attribute(values, size, isDouble) {
    return { componentDatatype: isDouble ? 5130 : 5126, componentsPerAttribute: size, values: values };
  }

  function primitive(Cesium, attributes, indices, positions, primitiveType, material, vs, fs) {
    return new Cesium.Primitive({
      geometryInstances: new Cesium.GeometryInstance({
        geometry: new Cesium.Geometry({
          attributes: attributes,
          indices: indices,
          primitiveType: primitiveType,
          boundingSphere: Cesium.BoundingSphere.fromVertices(positions)
        }),
        id: "eddie-rain3d"
      }),
      appearance: new Cesium.Appearance({
        material: material,
        translucent: true,
        closed: false,
        vertexShaderSource: vs,
        fragmentShaderSource: fs,
        renderState: Cesium.Appearance.getDefaultRenderState(true, false)
      }),
      allowPicking: false, // a click goes through the rain to the map's layers
      asynchronous: false,
      compressVertices: false,
      vertexCacheOptimize: false,
      interleave: false
    });
  }

  // The material's uniforms as Cesium renamed them (time -> time_0, ...), declared in the vertex
  // shader too: GLSL shares a uniform between the two shaders of a program.
  function sharedUniforms(material, vs) {
    var names = Object.keys(material._uniforms || {});
    var time = names.find(function (n) { return /^time_\d+$/.test(n); });
    var blend = names.find(function (n) { return /^blend_\d+$/.test(n); });
    if (!time || !blend) {
      throw new Error("the map engine's material uniforms were not found");
    }
    return "uniform float " + time + ";\nuniform float " + blend + ";\n" +
      vs.replace(/RAIN3D_TIME/g, time).replace(/RAIN3D_BLEND/g, blend);
  }

  // The drops and clouds of the cells wet in hour a or b (mm per cell index).
  function build(Cesium, data, a, b, grounds) {
    var lons = data.cells.lon, lats = data.cells.lat;
    var spacing = data.spacing_km || 1;
    var dLat = spacing / 111.2;
    var cells = [];
    var total = 0;
    var seen = {};
    [a, b].forEach(function (hour) {
      hour.i.forEach(function (index) {
        if (!seen[index]) {
          seen[index] = true;
          var peak = Math.max(a.byCell[index] || 0, b.byCell[index] || 0);
          if (peak >= MIN_MM) {
            cells.push({ index: index, a: a.byCell[index] || 0, b: b.byCell[index] || 0, peak: peak });
            total += peak * DROPS_PER_MM;
          }
        }
      });
    });
    if (!cells.length) {
      return null;
    }
    var scale = Math.min(1, MAX_DROPS / total);
    var counts = cells.map(function (cell) { return Math.max(1, Math.round(cell.peak * DROPS_PER_MM * scale)); });
    var drops = counts.reduce(function (s, n) { return s + n; }, 0);

    var dropPositions = new Float64Array(drops * 12);
    var dropInfo = new Float32Array(drops * 16);
    var dropRain = new Float32Array(drops * 12);
    var dropIndices = new Uint32Array(drops * 6);
    var cloudPositions = new Float64Array(cells.length * 12);
    var cloudInfo = new Float32Array(cells.length * 16);
    var cloudIndices = new Uint32Array(cells.length * 6);
    var d = 0;
    cells.forEach(function (cell, c) {
      var lon = lons[cell.index], lat = lats[cell.index];
      var dLon = spacing / (111.2 * Math.cos(lat * Math.PI / 180));
      var ground = grounds(cell.index, lon, lat);
      var n = counts[c];
      for (var k = 0; k < n; k++, d++) {
        var seed = cell.index * 997 + k * 7.31;
        var x = lon + (random(seed) - 0.5) * dLon;
        var y = lat + (random(seed + 1.7) - 0.5) * dLat;
        var phase = random(seed + 3.1);
        var speed = 1.1 + 0.4 * random(seed + 5.3);
        var rank = (k + 0.5) / n * cell.peak;
        for (var corner = 0; corner < 4; corner++) {
          toEcef(x, y, ground, dropPositions, d * 12 + corner * 3);
          dropInfo.set([corner, phase, speed, rank], d * 16 + corner * 4);
          dropRain.set([cell.a, cell.b, CLOUD_M], d * 12 + corner * 3);
        }
        dropIndices.set([d * 4, d * 4 + 1, d * 4 + 2, d * 4 + 1, d * 4 + 3, d * 4 + 2], d * 6);
      }
      // The cloud: a soft square about three cells wide, a little above the drops' start, shifted
      // and sized a little at random so the puffs merge into one uneven layer.
      var height = ground + CLOUD_M + 60 + random(cell.index + 0.9) * 300;
      var half = 1.5 * (0.85 + 0.3 * random(cell.index + 2.2));
      var cx = lon + (random(cell.index + 4.4) - 0.5) * 0.5 * dLon;
      var cy = lat + (random(cell.index + 6.6) - 0.5) * 0.5 * dLat;
      var corners = [[-1, -1, 0, 0], [1, -1, 1, 0], [1, 1, 1, 1], [-1, 1, 0, 1]];
      corners.forEach(function (corner, j) {
        toEcef(cx + corner[0] * half * dLon, cy + corner[1] * half * dLat, height, cloudPositions, c * 12 + j * 3);
        cloudInfo.set([corner[2], corner[3], cell.a, cell.b], c * 16 + j * 4);
      });
      cloudIndices.set([c * 4, c * 4 + 1, c * 4 + 2, c * 4, c * 4 + 2, c * 4 + 3], c * 6);
    });

    var dropMaterial = new Cesium.Material({
      fabric: { uniforms: { time: 0.0, blend: 0.0 }, source: DROP_MATERIAL },
      translucent: true
    });
    var dropVs = sharedUniforms(dropMaterial, DROP_VS);
    var cloudMaterial = new Cesium.Material({
      fabric: { uniforms: { blend: 0.0 }, source: CLOUD_MATERIAL },
      translucent: true
    });
    return {
      drops: primitive(Cesium, {
        position: attribute(dropPositions, 3, true),
        dropInfo: attribute(dropInfo, 4),
        rainMm: attribute(dropRain, 3)
      }, dropIndices, dropPositions, 4 /* TRIANGLES */, dropMaterial, dropVs, DROP_FS),
      clouds: primitive(Cesium, {
        position: attribute(cloudPositions, 3, true),
        cloudInfo: attribute(cloudInfo, 4)
      }, cloudIndices, cloudPositions, 4 /* TRIANGLES */, cloudMaterial, CLOUD_VS, CLOUD_FS),
      dropMaterial: dropMaterial,
      cloudMaterial: cloudMaterial,
      drops_count: drops,
      cells_count: cells.length
    };
  }

  // ---------------------------------------------------------------------------------------------
  // Data: the hours of the map around the timeline (replay) or the newest hours (live).
  // ---------------------------------------------------------------------------------------------
  // A replay is loaded in blocks of one UTC day (with 3 hours on each side), kept once loaded and
  // the next one asked ahead: a replay playing fast (30 min/s) then never waits for the backend.
  // (2026-11-30: one window that followed the clock was asked again at every hour while playing,
  // and each answer arrived too late to be used, so no rain fell.)
  var DAY = 24 * 3600000;
  var HOUR = 3600000;
  var MAX_BLOCKS = 4;
  var blocks = {}; // query -> prepared answer (or {empty, message}), replays
  var live = null; // the newest hours, live
  var inFlight = {}; // query -> true while asked
  var failed = {}; // request -> time of the failure, not asked again for a minute
  var liveLoaded = 0;

  // Where the rain is shown (2026-11-30): the current AOI section and everything upstream of it
  // (default), or the whole basin. Kept by eddie_weather for every viewer; asked again every 15 s,
  // so a section switched in the AOI panel (or the choice made on another screen) is followed.
  var area = null;
  var areaAsked = 0;
  var AREA_REFRESH_MS = 15000;
  var areaSelect = null;

  function applyArea(next) {
    if (!next || !next.key) {
      return;
    }
    if (!area || area.key !== next.key) {
      blocks = {};
      live = null;
      liveLoaded = 0;
      failed = {};
      shown = null;
    }
    area = next;
    if (areaSelect && areaSelect.value !== next.mode) {
      areaSelect.value = next.mode;
    }
  }

  function refreshArea(force) {
    if (!force && Date.now() - areaAsked < AREA_REFRESH_MS) {
      return;
    }
    areaAsked = Date.now();
    fetch(BACKEND_URL + "/weather/rain-area.json", { cache: "no-store" })
      .then(function (response) { return response.ok ? response.json() : null; })
      .then(function (next) {
        // An older backend without the choice: the whole basin.
        applyArea(next || { mode: "basin", key: "basin", label: "whole basin" });
      })
      .catch(function () {
        applyArea(area || { mode: "basin", key: "basin", label: "whole basin" });
      });
  }

  function chooseArea(mode) {
    fetch(BACKEND_URL + "/weather/rain-area.json", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ mode: mode })
    })
      .then(function (response) { return response.json(); })
      .then(function (next) {
        applyArea(next);
        areaAsked = Date.now();
        // The 2D rain layer follows: the map loads its view again with the new area.
        if (window.AlzetteTwin && typeof window.AlzetteTwin.reloadRain === "function") {
          window.AlzetteTwin.reloadRain();
        }
      })
      .catch(function () {
        note("Falling rain: the choice could not be saved (backend not reachable).");
      });
  }

  function prepare(answer) {
    answer.hours.forEach(function (hour) {
      hour.ms = Date.parse(hour.time);
      hour.byCell = {};
      hour.i.forEach(function (index, j) { hour.byCell[index] = hour.mm[j]; });
    });
    answer.startMs = Date.parse(answer.start);
    answer.endMs = Date.parse(answer.end);
    return answer;
  }

  function keep(query, answer) {
    blocks[query] = answer;
    answer.loadedAt = Date.now();
    var queries = Object.keys(blocks);
    if (queries.length > MAX_BLOCKS) {
      queries.sort(function (x, y) { return blocks[x].loadedAt - blocks[y].loadedAt; });
      delete blocks[queries[0]];
    }
  }

  function load(query, isLive) {
    if (inFlight[query] || (failed[query] && Date.now() - failed[query] < RETRY_MS)) {
      return;
    }
    inFlight[query] = true;
    fetch(BACKEND_URL + "/weather/map/cells.json?" + query)
      .then(function (response) {
        return response.json().then(function (body) { return { ok: response.ok, body: body }; });
      })
      .then(function (answer) {
        delete inFlight[query];
        var result;
        if (!answer.ok || !answer.body.cells) {
          failed[query] = Date.now();
          result = { live: isLive, query: query, empty: true, message: answer.body.message || "no rain stored" };
        } else {
          result = prepare(answer.body);
          result.live = isLive;
          result.query = query;
        }
        if (isLive) {
          live = result;
          liveLoaded = Date.now();
          shown = null;
        } else {
          keep(query, result);
        }
      })
      .catch(function (error) {
        delete inFlight[query];
        failed[query] = Date.now();
        note("The falling rain could not be loaded (" + error.message + ").");
      });
  }

  function iso(ms) {
    return new Date(ms).toISOString().slice(0, 19) + "Z";
  }

  // The block holding an hour: the whole replay when it is short, else that hour's UTC day.
  function blockQuery(clock, ms) {
    var start, end;
    if (clock.stop - clock.start <= 49 * HOUR) {
      start = Math.floor(clock.start / HOUR) * HOUR;
      end = Math.max(start + HOUR, Math.ceil(clock.stop / HOUR) * HOUR);
    } else {
      var day = Math.floor(ms / DAY) * DAY;
      start = day - 3 * HOUR;
      end = day + DAY + 3 * HOUR;
    }
    return "start=" + iso(start) + "&end=" + iso(end) + "&area=" + encodeURIComponent(area ? area.key : "basin");
  }

  // As soon as a replay is chosen, its first block is asked for: the map loads its colours at the
  // same time, instead of the drops waiting for the clock to reach the replayed days (2026-11-30:
  // on the twin the colours came first, the drops a moment later). The replay's clock is set to
  // its whole days (first 00:00Z to last 23:59:59Z), so this is the block the clock asks for.
  function prefetchReplay(state) {
    if (state.mode !== "REPLAY" || !state.replayDate || !area) {
      return;
    }
    var first = Date.parse(state.replayDate + "T00:00:00Z");
    var last = Date.parse((state.replayLast || state.replayDate) + "T23:59:59Z");
    if (!(first < last)) {
      return;
    }
    var query = blockQuery({ start: first, stop: last }, first);
    if (!blocks[query]) {
      load(query, false);
    }
  }

  // Which data the twin needs now; asks for it when it is not loaded.
  // The timeline decides, not the mode's name: a day's rain can be on the map while the panel
  // still says LIVE (seen on the twin, 28 November), and the drops must show the hour the map shows.
  function wanted(state, clock) {
    if (!area) {
      refreshArea(false);  // asked once; the answer (or the whole basin) comes back on its own
      return null;
    }
    var nearNow = clock && Math.abs(clock.current - Date.now()) < 3 * HOUR;
    if (!clock || nearNow) {
      if (!live || Date.now() - liveLoaded > LIVE_REFRESH_MS) {
        load("latest=" + LIVE_HOURS + "&area=" + encodeURIComponent(area ? area.key : "basin"), true);
      }
      return live;
    }
    var now = Math.floor(clock.current / HOUR) * HOUR;
    var query = blockQuery(clock, now);
    var block = blocks[query];
    if (!block || (block.empty && Date.now() - (failed[query] || 0) >= RETRY_MS)) {
      // Asked again after a minute when it had no data: the period may have been prepared since.
      load(query, false);
    }
    // The next block, ahead of the clock (it plays forward).
    var next = blockQuery(clock, now + 12 * HOUR);
    if (next !== query && !blocks[next]) {
      load(next, false);
    }
    if (block) {
      return block;
    }
    // Until it arrives, a loaded block that holds this hour (e.g. the previous day's margin).
    var held = Object.keys(blocks).map(function (q) { return blocks[q]; }).find(function (b) {
      return !b.empty && now >= b.startMs && now < b.endMs;
    });
    return held || null;
  }

  // An hour with numbers: measured by the stations, or the model rain where they do not reach.
  function usable(hour) {
    return hour.measured || hour.source === "model";
  }

  // The two hours to blend and how far: each hour is shown as it is at its middle.
  function hoursAt(answer, ms) {
    var hours = answer.hours.filter(usable);
    if (!hours.length) {
      return null;
    }
    if (answer.live) {
      var newest = hours[hours.length - 1];
      return { a: newest, b: newest, blend: 0 };
    }
    var t = (ms - answer.startMs) / 3600000 - 0.5;
    var all = answer.hours;
    var i = Math.max(0, Math.min(all.length - 1, Math.floor(t)));
    var j = Math.min(all.length - 1, i + 1);
    var a = all[i], b = all[j];
    if (!usable(a) && !usable(b)) {
      return null;
    }
    a = usable(a) ? a : b;
    b = usable(b) ? b : a;
    return { a: a, b: b, blend: Math.max(0, Math.min(1, t - i)) };
  }

  // ---------------------------------------------------------------------------------------------
  // The scene
  // ---------------------------------------------------------------------------------------------
  var scene = null;
  var built = null; // {drops, clouds, ...} in the scene
  var shown = null; // key of the hours built
  var groundCache = {};
  var groundMissing = 0;
  var refineAt = 0;
  var refines = 0;
  var startedMs = Date.now();

  function remove() {
    if (built && scene && !scene.isDestroyed()) {
      scene.primitives.remove(built.drops);
      scene.primitives.remove(built.clouds);
      repaint();
    }
    built = null;
    shown = null;
  }

  function groundOf(index, lon, lat) {
    if (groundCache[index] !== undefined) {
      return groundCache[index];
    }
    var height;
    try {
      height = scene.globe && scene.globe.getHeight({
        longitude: lon * Math.PI / 180, latitude: lat * Math.PI / 180, height: 0
      });
    } catch (e) {
      height = undefined;
    }
    if (typeof height === "number" && isFinite(height)) {
      groundCache[index] = height;
      return height;
    }
    groundMissing++;
    return DEFAULT_GROUND_M;
  }

  function className(mm) {
    for (var i = 0; i < WMO.length; i++) {
      if (mm >= WMO[i][0]) {
        return WMO[i][1];
      }
    }
    return "dry";
  }

  function localHour(ms) {
    return new Date(ms).toLocaleTimeString("en-GB", { timeZone: "Europe/Luxembourg", hour: "2-digit", minute: "2-digit" });
  }

  function localDate(ms) {
    return new Date(ms).toLocaleDateString("en-GB", { timeZone: "Europe/Luxembourg", day: "2-digit", month: "2-digit", year: "numeric" });
  }

  function describe(pair, answer) {
    var hour = pair.blend < 0.5 ? pair.a : pair.b;
    var wet = hour.mm.length;
    var max = wet ? Math.max.apply(null, hour.mm) : 0;
    var heavy = hour.mm.filter(function (v) { return v >= 10; }).length;
    var from = localHour(hour.ms), to = localHour(hour.ms + 3600000);
    if (from === to) {
      to += " (clocks back one hour)";  // the last Sunday of October: 02:00 summer time to 02:00 winter time
    }
    var model = hour.source === "model";
    var when = "Falling rain, " + localDate(hour.ms) + " " + from + "–" + to + " (Luxembourg)" +
      (answer.live ? ", newest hour" : "");
    var source = model
      ? " Model rain (ERA5" + (hour.quality === "provisional" ? " / forecast" : "") +
        "), one value per sub-catchment: not measured."
      : " Measured by the 30 ASTA stations.";
    if (answer.area && answer.area.label) {
      source = " Shown for " + answer.area.label + "." + source;
    }
    if (!wet) {
      return when + ": dry." + source;
    }
    return when + ": " + wet + " of " + answer.cells.lon.length + " km² cells wet, up to " + max.toFixed(1) +
      " mm/h (" + className(max) + ")" + (heavy ? ", heavy over " + heavy + " km²" : "") + "." + source +
      " More drops = more rain; heights not to scale.";
  }

  var lastNote = "";
  var broken = false;
  var noteElement = null;
  var checkbox = null;

  function note(text) {
    lastNote = text;
    if (noteElement && noteElement.textContent !== text) {
      noteElement.textContent = text;
    }
  }

  function tick() {
    var t = findTerria();
    var Cesium = cesiumClasses();
    var currentScene = t && t.cesium && t.cesium.scene;
    if (currentScene !== scene) {
      remove();
      scene = currentScene || null;
      groundCache = {};
    }
    var twin = window.AlzetteTwin;
    var state = twin && twin.getState ? twin.getState() : null;
    if (!state) {
      return;
    }
    if (state.layers.rain && enabled) {
      prefetchReplay(state);
    }
    if (!state.layers.rain) {
      remove();
      note(enabled ? "Falling rain: shown with the rain layer, on the 3D map." : "Falling rain: off.");
      return;
    }
    if (!enabled) {
      remove();
      note("Falling rain: off.");
      return;
    }
    if (!scene || scene.mode !== 3) {
      remove();
      note("Falling rain: switch the map to 3D to see the rain fall.");
      return;
    }
    if (!Cesium) {
      note("Falling rain: not available (the map's 3D engine was not found).");
      return;
    }
    var clock = twin.clock ? twin.clock() : null;
    var answer = wanted(state, clock);
    if (!answer) {
      note("Falling rain: loading the stations' rain…");
      return;
    }
    if (answer.empty) {
      remove();
      note("Falling rain: " + answer.message);
      return;
    }
    var pair = hoursAt(answer, clock ? clock.current : Date.now());
    if (!pair) {
      remove();
      note("Falling rain: no rain stored for this time yet (stations: last 366 days; model rain: the years the backfill has reached).");
      return;
    }
    var key = answer.query + "|" + pair.a.time + "|" + pair.b.time;
    if (key !== shown) {
      refines = 0;
    }
    var refine = groundMissing > 0 && refines < 5 && Date.now() > refineAt;
    if (key !== shown || refine) {
      refines += key === shown ? 1 : 0;
      remove();
      groundMissing = 0;
      var next = build(Cesium, answer, pair.a, pair.b, groundOf);
      if (next) {
        scene.primitives.add(next.drops);
        scene.primitives.add(next.clouds);
        built = next;
        built.dropMaterial.uniforms.blend = -1; // set below, with a repaint
      }
      shown = key;
      // The terrain may not be loaded yet: build again later with its heights.
      refineAt = Date.now() + 3000;
    }
    if (built && built.dropMaterial.uniforms.blend !== pair.blend) {
      built.dropMaterial.uniforms.blend = pair.blend;
      built.cloudMaterial.uniforms.blend = pair.blend;
      built.dropMaterial.uniforms.time = REDUCED ? 0.37 : built.dropMaterial.uniforms.time;
      repaint();
    }
    note(describe(pair, answer));
  }

  // Terria stops drawing the map when nothing moves; while rain falls, it is asked to go on.
  function repaint() {
    var t = findTerria();
    var viewer = t && t.cesium;
    if (viewer && typeof viewer.notifyRepaintRequired === "function") {
      viewer.notifyRepaintRequired();
    }
    if (scene && !scene.isDestroyed()) {
      scene.requestRender();
    }
  }

  function animate() {
    if (built && !REDUCED) {
      // Seconds, kept small for the shader's precision.
      built.dropMaterial.uniforms.time = ((Date.now() - startedMs) / 1000) % 1000;
      repaint();
    }
    window.requestAnimationFrame(animate);
  }

  // A line under the Rain panel's note (in-depth mode): the switch and what is falling.
  function attachNote() {
    if (noteElement && document.body.contains(noteElement)) {
      return;
    }
    var info = document.getElementById("water-level-control-rain-info");
    if (!info || !info.parentNode) {
      return;
    }
    var box = document.createElement("div");
    box.id = "eddie-rain3d-control";
    box.className = "wl-note";
    var label = document.createElement("label");
    label.style.display = "flex";
    label.style.alignItems = "center";
    label.style.gap = "6px";
    checkbox = document.createElement("input");
    checkbox.type = "checkbox";
    checkbox.checked = enabled;
    checkbox.addEventListener("change", function () {
      setEnabled(checkbox.checked);
    });
    label.appendChild(checkbox);
    label.appendChild(document.createTextNode("Falling rain in 3D"));
    // The area the rain is shown for: the 2D layer and the drops follow it.
    var areaRow = document.createElement("label");
    areaRow.style.display = "flex";
    areaRow.style.alignItems = "center";
    areaRow.style.gap = "6px";
    areaRow.style.margin = "4px 0";
    areaRow.appendChild(document.createTextNode("Rain shown for"));
    areaSelect = document.createElement("select");
    areaSelect.id = "eddie-rain-area";
    [["upstream", "Section and upstream"], ["basin", "Whole basin"]].forEach(function (option) {
      var o = document.createElement("option");
      o.value = option[0];
      o.textContent = option[1];
      areaSelect.appendChild(o);
    });
    areaSelect.value = area ? area.mode : "upstream";
    areaSelect.title = "Section and upstream: the rain that can reach the river at the AOI section " +
      "(its sub-catchments and everything upstream). Whole basin: all the rain, to compare.";
    areaSelect.addEventListener("change", function () {
      chooseArea(areaSelect.value);
    });
    areaRow.appendChild(areaSelect);
    box.appendChild(areaRow);
    noteElement = document.createElement("div");
    noteElement.id = "eddie-rain3d-note";
    noteElement.textContent = lastNote;
    box.insertBefore(label, areaRow);
    box.appendChild(noteElement);
    info.parentNode.insertBefore(box, info.nextSibling);
  }

  function setEnabled(on) {
    enabled = !!on;
    try {
      window.localStorage.setItem("eddie-rain3d", enabled ? "on" : "off");
    } catch (e) {
      // Not remembered: the default (on) comes back on the next visit.
    }
    if (checkbox) {
      checkbox.checked = enabled;
    }
    tick();
  }

  function start() {
    setInterval(function () {
      attachNote();
      refreshArea(false);
      if (broken) {
        return;
      }
      try {
        tick();
      } catch (error) {
        // Stopped until the page is reloaded: the rest of the twin goes on without it.
        broken = true;
        try {
          remove();
        } catch (e) {
          built = null;
        }
        note("Falling rain: stopped after an error (" + error.message + ").");
        if (window.console) {
          window.console.error("[eddie-rain3d]", error);
        }
      }
    }, 250);
    window.requestAnimationFrame(animate);
  }

  window.EddieRain3D = {
    setEnabled: setEnabled,
    state: function () {
      return {
        enabled: enabled, note: lastNote, drops: built ? built.drops_count : 0,
        cells: built ? built.cells_count : 0, hours: shown
      };
    }
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", start);
  } else {
    start();
  }
})();
