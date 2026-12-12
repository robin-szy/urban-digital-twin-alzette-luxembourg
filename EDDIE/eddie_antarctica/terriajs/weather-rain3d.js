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
// Hours still to come are the forecast (2026-12-03), labelled so.
// Shown only inside the area of interest (2026-12-02): the same area as the buildings (Robin's AOI:
// the official watersheds along the section + 500 m along the river); a cell partly inside it
// gets drops on its inside part only, as many as that part's share of the cell.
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
  // Lagloire, 2026-12-10 (for the presentation): denser rain, and a clear difference between light
  // and heavy rain - twice the drops per mm/h (26 in the prototype), faint thin streaks in light
  // rain, bright thick ones in heavy rain.
  var DROPS_PER_MM = 50; // drops per 1 km cell per mm/h
  var MAX_DROPS = 100000;
  // The falling rain asks the map to redraw the whole scene at every frame (up to 60 a second).
  // Lagloire, 2026-12-10: capping it at 24 was tried and looked worse on the twin; back to every frame.
  var RAIN_FPS = 60;
  // Lagloire, 2026-12-10: the drops of a 12-hour window are made for each cell's wettest hour, but
  // only the hour shown must stay under MAX_DROPS; the window may hold up to MAX_WINDOW_DROPS.
  // (It scaled them all so that the sum of every cell's wettest hour stayed under MAX_DROPS: on a
  // stormy day each hour showed far fewer drops than before the window, as seen on the twin.)
  var MAX_WINDOW_DROPS = 200000;
  // Lagloire, 2026-12-10 (B): the drops carry the rain of WINDOW_HOURS hours, so a replay goes on
  // for that many hours without rebuilding them (it was rebuilt at every hour: every 2-6 s at
  // 10-30 min/s, which made the map stutter); the "blend" uniform is the time in the window, in hours.
  var WINDOW_HOURS = 12;
  // Near rain (A): seen from close to the ground, the basin's rain is far too sparse (about 26
  // drops per km2 and mm/h, falling from 2.5 km: about one drop per km2 in the last 100 m), so it
  // only "rains up". Under NEAR_MAX_EYE_M, short drops also fall from NEAR_FALL_M within
  // NEAR_RADIUS_M of the camera, as many as the rain of the cell under it asks for.
  // 2026-12-10, second version (asked on the twin: heavy rain looked light in the street, and the
  // map slowed down): more drops, denser near the camera, from 80 m, longer and brighter streaks
  // in heavy rain, all of them only at 30 mm/h (it was 8: heavy rain looked like moderate rain);
  // the terrain under them read on a 9 x 9 grid (81 lookups instead of one per drop, which made
  // every rebuild slow while the camera moved).
  // Lagloire, 2026-12-11 (asked on the twin: the rain must look as strong in the street as from the
  // air): the near rain follows the same rules as the rain seen from the air - its drops grow in
  // number with the rain up to the "extreme" class (50 mm/h; it stopped at 25, so heavy and extreme
  // looked alike in the street), with the same brightness and width for the same mm/h (RAIN_LOOK_GLSL;
  // light rain was fainter in the street), a length on the same curve, and thinned as much as the
  // rain seen from the air when a stormy window holds more drops than MAX_DROPS. Same 800 drops per
  // mm/h as before up to 25 mm/h.
  var NEAR_RADIUS_M = 300;
  var NEAR_FALL_M = 80;
  var NEAR_MAX_DROPS = 40000;
  var NEAR_FULL_MM = 50; // all the near drops fall at this rain (mm/h) and above: "extreme"
  var NEAR_LENGTH_DIVISOR = 26; // near drops are this many times shorter (650 m -> 25 m)
  var NEAR_MAX_EYE_M = 1500;
  var NEAR_MOVE_M = 100; // built again around the camera once it moved this far
  var NEAR_GRID = 9;
  // Wind (Lagloire, 2026-12-11, asked on the twin: real rain is not always straight, it leans with
  // the wind; a first version on 17 Nov slanted its screen rain by the wind). The 10 m wind of the
  // time shown at the centre of the area, hourly, from Open-Meteo: ERA5 for the past (as the model
  // rain), the forecast model for the last WIND_RECENT_DAYS days and the coming days. The drops move
  // with the wind as they fall: tilt = wind speed / fall speed of the rain's typical drop, at most
  // WIND_MAX_TILT (70 degrees), with gusts of +-25 % over a few seconds.
  var WIND_ARCHIVE_URL = "https://archive-api.open-meteo.com/v1/archive";
  var WIND_FORECAST_URL = "https://api.open-meteo.com/v1/forecast";
  var WIND_RECENT_DAYS = 80;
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
  // Lagloire, 2026-12-11: one look for the rain seen from the air and in the street (the near rain
  // had its own brightness and width). Length in metres for the rain from the air (the near rain
  // divides it by NEAR_LENGTH_DIVISOR), width in pixels, alpha of the head (the tail fades to 10 %).
  var RAIN_LOOK_GLSL = [
    "float rainSize(float mm) { return log2(1.0 + max(mm, 0.0)); }",
    "float rainLength(float mm) { return clamp(120.0 + 90.0 * rainSize(mm), 100.0, 650.0); }",
    "float rainWidth(float mm) { return clamp(0.8 + 0.7 * rainSize(mm), 0.8, 4.5); }",
    "float rainAlpha(float mm, float tail) { return (0.25 + 0.6 * smoothstep(0.3, 20.0, mm)) * (tail > 0.5 ? 0.1 : 1.0); }",
    // Lagloire, 2026-12-12 (asked on the twin: the drops should not all lean by exactly the same
    // angle, but as in reality): every drop has its own size, drawn from the rain's real drop sizes,
    // so its own fall speed and its own lean in the same wind - small drops fall slowly and lean
    // more, big ones fall fast and stand straighter. Sizes: the Marshall-Palmer distribution of the
    // hour's rain, N(D) ~ exp(-L D) with L = 4.1 R^-0.21 per mm, weighted by the drop's cross-section
    // (what catches the light, so what the eye sees): D ~ Gamma(3, L), mean 0.73 R^0.21 mm, kept in
    // 0.3-6 mm (bigger drops break up). Fall speed: Atlas et al. (1973), 9.65 - 10.3 exp(-0.6 D) m/s.
    // Small drops are fainter too (they catch less light).
    "float rainFallSpeedOf(float d) { return max(9.65 - 10.3 * exp(-0.6 * d), 0.5); }",
    "float rainDropSize(float mm, float seed) {",
    "  float rate = 4.1 * pow(max(mm, 0.1), -0.21);",
    "  float sum = 0.0;",
    "  for (int k = 1; k <= 3; k++) {",
    "    sum -= log(max(fract(sin(seed * 12.9898 + float(k) * 78.233) * 43758.5453), 0.0001));",
    "  }",
    "  return clamp(sum / rate, 0.3, 6.0);",
    "}",
    "float rainDropShade(float d) { return 0.35 + 0.65 * smoothstep(0.3, 1.5, d); }",
    // Horizontal metres a drop of size d (mm) moves per metre of fall: the wind (east, north m/s,
    // with gusts) over its fall speed, at most tan(70 degrees).
    "vec3 rainDrift(vec3 up, float d) {",
    "  vec3 east = normalize(cross(vec3(0.0, 0.0, 1.0), up));",
    "  vec3 north = cross(up, east);",
    "  float gust = 1.0 + 0.25 * sin(RAIN3D_TIME * 0.9) * sin(RAIN3D_TIME * 0.31 + 1.3);",
    "  vec3 w = (RAIN3D_WIND_E * east + RAIN3D_WIND_N * north) * gust / rainFallSpeedOf(d);",
    "  float l = length(w);",
    "  return l > 2.75 ? w * (2.75 / l) : w;",
    "}"
  ].join("\n");

  // The rain of the window's hours (three vec4 attributes) at the time in the window.
  var WINDOW_GLSL = [
    "in vec4 rainA;",
    "in vec4 rainB;",
    "in vec4 rainC;",
    "float hourMm(int i) {",
    "  if (i < 4) { return i == 0 ? rainA.x : i == 1 ? rainA.y : i == 2 ? rainA.z : rainA.w; }",
    "  if (i < 8) { return i == 4 ? rainB.x : i == 5 ? rainB.y : i == 6 ? rainB.z : rainB.w; }",
    "  return i == 8 ? rainC.x : i == 9 ? rainC.y : i == 10 ? rainC.z : rainC.w;",
    "}",
    "float windowMm() {",
    "  float pos = clamp(RAIN3D_BLEND, 0.0, 11.0);",
    "  int i = int(floor(pos));",
    "  return mix(hourMm(i), hourMm(min(i + 1, 11)), pos - floor(pos));",
    "}"
  ].join("\n");

  var DROP_VS = [
    "in vec3 position3DHigh;",
    "in vec3 position3DLow;",
    "in float batchId;",
    "in vec4 dropInfo;", // corner (0, 1 at the head, 2, 3 at the tail), phase, falls per second, rank (mm)
    WINDOW_GLSL,
    RAIN_LOOK_GLSL,
    "out float v_alpha;",
    "void main() {",
    "  float mm = windowMm();",
    "  if (dropInfo.w >= mm) {",
    "    gl_Position = vec4(2.0, 2.0, 2.0, 1.0);", // outside the view: not drawn
    "    v_alpha = 0.0;",
    "    return;",
    "  }",
    "  float tail = floor(dropInfo.x / 2.0);",
    "  float side = mod(dropInfo.x, 2.0) * 2.0 - 1.0;",
    "  float len = rainLength(mm);",
    "  float width = rainWidth(mm);",
    "  vec4 base = czm_computePosition();",
    "  vec3 world = position3DHigh + position3DLow;",
    "  vec3 up = normalize(vec3(world.x, world.y, world.z / (1.0 - 6.69437999014e-3)));",
    "  float fall = RAIN3D_FALL;",
    "  float head = fall * (1.0 - fract(RAIN3D_TIME * dropInfo.z + dropInfo.y));",
    "  float size = rainDropSize(mm, dropInfo.y);", // this drop's diameter (mm)
    "  vec3 path = normalize(up - rainDrift(up, size));", // up the drop's path, against the wind
    "  float rise = max(dot(path, up), 0.2);",
    "  vec4 h = czm_modelViewProjectionRelativeToEye * vec4(base.xyz + up * head, 1.0);",
    "  vec4 t = czm_modelViewProjectionRelativeToEye * vec4(base.xyz + up * head + path * min(len, (fall - head) / rise), 1.0);",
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
    "  v_alpha = rainAlpha(mm, tail) * rainDropShade(size);",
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
    "  material.diffuse = vec3(0.80, 0.89, 0.96) + 0.0 * vec3(time, blend, windE + windN);",
    "  material.alpha = materialInput.st.x;",
    "  return material;",
    "}"
  ].join("\n");

  var CLOUD_VS = [
    "in vec3 position3DHigh;",
    "in vec3 position3DLow;",
    "in float batchId;",
    "in vec4 cloudInfo;", // u, v across the square
    WINDOW_GLSL,
    "out vec4 v_cloud;",
    "void main() {",
    "  vec4 p = czm_computePosition();",
    "  float mm = windowMm();",
    "  v_cloud = vec4(cloudInfo.xy, mm, mm);",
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
    var windE = names.find(function (n) { return /^windE_\d+$/.test(n); });
    var windN = names.find(function (n) { return /^windN_\d+$/.test(n); });
    if (!time || !blend || !windE || !windN) {
      throw new Error("the map engine's material uniforms were not found");
    }
    return "uniform float " + time + ";\nuniform float " + blend + ";\nuniform float " + windE +
      ";\nuniform float " + windN + ";\n" +
      vs.replace(/RAIN3D_TIME/g, time).replace(/RAIN3D_BLEND/g, blend)
        .replace(/RAIN3D_WIND_E/g, windE).replace(/RAIN3D_WIND_N/g, windN);
  }

  // The same for a material with the blend uniform only (the clouds).
  function sharedBlend(material, vs) {
    var names = Object.keys(material._uniforms || {});
    var blend = names.find(function (n) { return /^blend_\d+$/.test(n); });
    if (!blend) {
      throw new Error("the map engine's material uniforms were not found");
    }
    return "uniform float " + blend + ";\n" + vs.replace(/RAIN3D_BLEND/g, blend);
  }

  // Point in polygons (rings of [lon, lat]; holes after the outer ring), even-odd rule.
  function inside(polygons, x, y) {
    var hit = false;
    for (var p = 0; p < polygons.length; p++) {
      for (var r = 0; r < polygons[p].length; r++) {
        var ring = polygons[p][r];
        for (var i = 0, j = ring.length - 1; i < ring.length; j = i++) {
          var xi = ring[i][0], yi = ring[i][1], xj = ring[j][0], yj = ring[j][1];
          if ((yi > y) !== (yj > y) && x < (xj - xi) * (y - yi) / (yj - yi) + xi) {
            hit = !hit;
          }
        }
      }
    }
    return hit;
  }

  // The drops and clouds of the cells wet in any hour of the window (up to WINDOW_HOURS hours,
  // each with mm per cell index); a cell gets drops for its wettest hour, ranked, so fewer fall
  // in its drier hours.
  function build(Cesium, data, hours, grounds) {
    var lons = data.cells.lon, lats = data.cells.lat;
    var shares = data.cells.share || null; // part of each cell inside the area (2026-12-02)
    var parts = data.cells.parts || {}; // a cell partly inside: its inside part's outline
    var spacing = data.spacing_km || 1;
    var dLat = spacing / 111.2;
    var cells = [];
    var total = 0;
    var seen = {};
    hours.forEach(function (hour) {
      hour.i.forEach(function (index) {
        if (!seen[index]) {
          seen[index] = true;
          var mm = [];
          for (var h = 0; h < WINDOW_HOURS; h++) {
            mm.push(hours[Math.min(h, hours.length - 1)].byCell[index] || 0);
          }
          var peak = Math.max.apply(null, mm);
          var share = shares ? shares[index] : 1;
          if (peak >= MIN_MM && share > 0) {
            cells.push({ index: index, mm: mm, peak: peak, share: share });
            total += peak * DROPS_PER_MM * share;
          }
        }
      });
    });
    if (!cells.length) {
      return null;
    }
    // As many drops in the busiest hour of the window as before the window (at most MAX_DROPS
    // shown at once), and at most MAX_WINDOW_DROPS made for the whole window.
    var busiest = 0;
    for (var hh = 0; hh < WINDOW_HOURS; hh++) {
      var hourTotal = 0;
      for (var ci = 0; ci < cells.length; ci++) {
        hourTotal += cells[ci].mm[hh] * DROPS_PER_MM * cells[ci].share;
      }
      busiest = Math.max(busiest, hourTotal);
    }
    var scale = Math.min(1, MAX_DROPS / Math.max(busiest, 1e-9));
    scale = Math.min(scale, MAX_WINDOW_DROPS / total);
    // Where each cell's drops fall (lon, lat pairs): anywhere in a whole cell; inside the area's
    // part of a cell partly inside it (drawn again until inside, the same draws every time).
    var spots = cells.map(function (cell) {
      var lon = lons[cell.index], lat = lats[cell.index];
      var dLon = spacing / (111.2 * Math.cos(lat * Math.PI / 180));
      var n = Math.max(1, Math.round(cell.peak * DROPS_PER_MM * cell.share * scale));
      var outline = parts[String(cell.index)];
      var out = [];
      for (var tries = 0; out.length < 2 * n && tries < 12 * n; tries++) {
        var seed = cell.index * 997 + tries * 7.31;
        var x = lon + (random(seed) - 0.5) * dLon;
        var y = lat + (random(seed + 1.7) - 0.5) * dLat;
        if (!outline || inside(outline, x, y)) {
          out.push(x, y);
        }
      }
      return out;
    });
    var counts = spots.map(function (s) { return s.length / 2; });
    var drops = counts.reduce(function (s, n) { return s + n; }, 0);
    if (!drops) {
      return null;
    }

    var dropPositions = new Float64Array(drops * 12);
    var dropInfo = new Float32Array(drops * 16);
    var dropRain = [new Float32Array(drops * 16), new Float32Array(drops * 16), new Float32Array(drops * 16)];
    var dropIndices = new Uint32Array(drops * 6);
    var cloudPositions = new Float64Array(cells.length * 12);
    var cloudInfo = new Float32Array(cells.length * 16);
    var cloudRain = [new Float32Array(cells.length * 16), new Float32Array(cells.length * 16),
      new Float32Array(cells.length * 16)];
    var cloudIndices = new Uint32Array(cells.length * 6);
    var d = 0;
    cells.forEach(function (cell, c) {
      var lon = lons[cell.index], lat = lats[cell.index];
      var dLon = spacing / (111.2 * Math.cos(lat * Math.PI / 180));
      var ground = grounds(cell.index, lon, lat);
      var n = counts[c];
      var spot = spots[c];
      var sumX = 0, sumY = 0;
      for (var k = 0; k < n; k++, d++) {
        var seed = cell.index * 997 + k * 7.31;
        var x = spot[2 * k];
        var y = spot[2 * k + 1];
        sumX += x;
        sumY += y;
        var phase = random(seed + 3.1);
        var speed = 1.1 + 0.4 * random(seed + 5.3);
        var rank = (k + 0.5) / n * cell.peak;
        for (var corner = 0; corner < 4; corner++) {
          toEcef(x, y, ground, dropPositions, d * 12 + corner * 3);
          dropInfo.set([corner, phase, speed, rank], d * 16 + corner * 4);
          for (var q = 0; q < 3; q++) {
            dropRain[q].set(cell.mm.slice(4 * q, 4 * q + 4), d * 16 + corner * 4);
          }
        }
        dropIndices.set([d * 4, d * 4 + 1, d * 4 + 2, d * 4 + 1, d * 4 + 3, d * 4 + 2], d * 6);
      }
      // The cloud: a soft square about three cells wide, a little above the drops' start, shifted
      // and sized a little at random so the puffs merge into one uneven layer; over the drops (the
      // inside part of a cell partly in the area), a little smaller where only a part rains.
      var height = ground + CLOUD_M + 60 + random(cell.index + 0.9) * 300;
      var half = (cell.share < 1 ? 0.9 + 0.6 * cell.share : 1.5) * (0.85 + 0.3 * random(cell.index + 2.2));
      var mx = n ? sumX / n : lon, my = n ? sumY / n : lat;
      var cx = mx + (random(cell.index + 4.4) - 0.5) * 0.5 * dLon * cell.share;
      var cy = my + (random(cell.index + 6.6) - 0.5) * 0.5 * dLat * cell.share;
      var corners = [[-1, -1, 0, 0], [1, -1, 1, 0], [1, 1, 1, 1], [-1, 1, 0, 1]];
      corners.forEach(function (corner, j) {
        toEcef(cx + corner[0] * half * dLon, cy + corner[1] * half * dLat, height, cloudPositions, c * 12 + j * 3);
        cloudInfo.set([corner[2], corner[3], 0, 0], c * 16 + j * 4);
        for (var q = 0; q < 3; q++) {
          cloudRain[q].set(cell.mm.slice(4 * q, 4 * q + 4), c * 16 + j * 4);
        }
      });
      cloudIndices.set([c * 4, c * 4 + 1, c * 4 + 2, c * 4, c * 4 + 2, c * 4 + 3], c * 6);
    });

    var dropMaterial = new Cesium.Material({
      fabric: { uniforms: { time: 0.0, blend: 0.0, windE: 0.0, windN: 0.0 }, source: DROP_MATERIAL },
      translucent: true
    });
    var dropVs = sharedUniforms(dropMaterial, DROP_VS.replace(/RAIN3D_FALL/g, CLOUD_M.toFixed(1)));
    var cloudMaterial = new Cesium.Material({
      fabric: { uniforms: { blend: 0.0 }, source: CLOUD_MATERIAL },
      translucent: true
    });
    return {
      drops: primitive(Cesium, {
        position: attribute(dropPositions, 3, true),
        dropInfo: attribute(dropInfo, 4),
        rainA: attribute(dropRain[0], 4),
        rainB: attribute(dropRain[1], 4),
        rainC: attribute(dropRain[2], 4)
      }, dropIndices, dropPositions, 4 /* TRIANGLES */, dropMaterial, dropVs, DROP_FS),
      clouds: primitive(Cesium, {
        position: attribute(cloudPositions, 3, true),
        cloudInfo: attribute(cloudInfo, 4),
        rainA: attribute(cloudRain[0], 4),
        rainB: attribute(cloudRain[1], 4),
        rainC: attribute(cloudRain[2], 4)
      }, cloudIndices, cloudPositions, 4 /* TRIANGLES */, cloudMaterial, sharedBlend(cloudMaterial, CLOUD_VS), CLOUD_FS),
      dropMaterial: dropMaterial,
      cloudMaterial: cloudMaterial,
      drops_count: drops,
      cells_count: cells.length,
      scale: scale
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

  // Where the rain is shown (2026-12-02): the current area of interest, the same as the buildings
  // (until then the AOI section and everything upstream, or the whole basin, by choice). Asked
  // again every 15 s, so a section switched in the AOI panel is followed.
  var area = null;
  var areaAsked = 0;
  var AREA_REFRESH_MS = 15000;
  var areaText = null;

  function areaLabel(a) {
    if (!a || a.mode !== "aoi") {
      return "the whole basin" + (a && a.note ? " (" + a.note + ")" : "");
    }
    return a.label + " - area of interest, " + (a.area_km2 != null ? a.area_km2 + " km², " : "") +
      "official watersheds + 500 m along the river" + (a.degraded ? " (stand-in area: " + (a.note || "") + ")" : "");
  }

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
    if (areaText) {
      areaText.textContent = "Rain shown for: " + areaLabel(next);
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
        // An older backend without it: the whole basin.
        applyArea(next || { mode: "basin", key: "basin", label: "whole basin" });
      })
      .catch(function () {
        applyArea(area || { mode: "basin", key: "basin", label: "whole basin" });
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

  // The window of hours the drops carry (B): the hour now and the next ones, WINDOW_HOURS in all,
  // kept while the clock stays inside it (`current`: the window built, or null). An hour without
  // usable rain takes the nearest usable one of the window (as the two hours blended did), else dry.
  function windowAt(answer, ms, current) {
    if (answer.live) {
      var usableHours = answer.hours.filter(usable);
      var newest = usableHours[usableHours.length - 1];
      return { key: answer.query + "|live|" + newest.time, query: answer.query, start: 0, hours: [newest], pos: 0 };
    }
    var all = answer.hours;
    var t = (ms - answer.startMs) / 3600000 - 0.5;
    var i = Math.max(0, Math.min(all.length - 1, Math.floor(t)));
    var start = i;
    if (current && current.query === answer.query && i >= current.start &&
        Math.min(i + 1, all.length - 1) <= current.start + WINDOW_HOURS - 1) {
      start = current.start;
    }
    var raw = all.slice(start, start + WINDOW_HOURS);
    var hours = raw.map(function (hour, k) {
      if (usable(hour)) {
        return hour;
      }
      for (var step = 1; step < raw.length; step++) {
        var near = [raw[k - step], raw[k + step]].find(function (h) { return h && usable(h); });
        if (near) {
          return near;
        }
      }
      return { i: [], mm: [], byCell: {}, time: hour.time, ms: hour.ms };
    });
    return {
      key: answer.query + "|" + start, query: answer.query, start: start, hours: hours,
      pos: Math.max(0, Math.min(hours.length - 1, t - start))
    };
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

  // ---------------------------------------------------------------------------------------------
  // Near rain (A): short drops around the camera when it is close to the ground.
  // ---------------------------------------------------------------------------------------------
  var NEAR_VS = [
    "in vec3 position3DHigh;",
    "in vec3 position3DLow;",
    "in float batchId;",
    "in vec4 dropInfo;", // corner, phase, falls per second, rank (mm)
    RAIN_LOOK_GLSL,
    "out float v_alpha;",
    "void main() {",
    "  float mm = RAIN3D_BLEND;", // the rain of the cell under the camera, now
    "  if (dropInfo.w >= mm) {",
    "    gl_Position = vec4(2.0, 2.0, 2.0, 1.0);",
    "    v_alpha = 0.0;",
    "    return;",
    "  }",
    "  float tail = floor(dropInfo.x / 2.0);",
    "  float side = mod(dropInfo.x, 2.0) * 2.0 - 1.0;",
    "  float len = rainLength(mm) / RAIN3D_LENGTH_DIVISOR;",
    "  float width = rainWidth(mm);",
    "  vec4 base = czm_computePosition();",
    "  vec3 world = position3DHigh + position3DLow;",
    "  vec3 up = normalize(vec3(world.x, world.y, world.z / (1.0 - 6.69437999014e-3)));",
    "  float fall = RAIN3D_FALL;",
    "  float head = fall * (1.0 - fract(RAIN3D_TIME * dropInfo.z + dropInfo.y));",
    "  float size = rainDropSize(mm, dropInfo.y);", // this drop's diameter (mm)
    "  vec3 drift = rainDrift(up, size);", // the drop comes from upwind and lands on its spot
    "  float rise = inversesqrt(1.0 + dot(drift, drift));",
    "  float top = min(head + len * rise, fall);",
    "  vec4 h = czm_modelViewProjectionRelativeToEye * vec4(base.xyz + (up - drift) * head, 1.0);",
    "  vec4 t = czm_modelViewProjectionRelativeToEye * vec4(base.xyz + (up - drift) * top, 1.0);",
    "  if (h.w <= 0.0 || t.w <= 0.0) {",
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
    "  v_alpha = rainAlpha(mm, tail) * rainDropShade(size);",
    "}"
  ].join("\n");

  var near = null; // { drops, material, lon, lat, scene }
  var nearBuiltAt = 0;

  function removeNear() {
    if (near && near.scene && !near.scene.isDestroyed()) {
      near.scene.primitives.remove(near.drops);
      repaint();
    }
    near = null;
  }

  function hideAll() {
    remove();
    removeNear();
  }

  function heightAt(lon, lat) {
    try {
      var h = scene.globe && scene.globe.getHeight({
        longitude: lon * Math.PI / 180, latitude: lat * Math.PI / 180, height: 0
      });
      return typeof h === "number" && isFinite(h) ? h : null;
    } catch (e) {
      return null;
    }
  }

  // The terrain around (lon, lat) on a NEAR_GRID x NEAR_GRID grid over the near disc's square, for
  // the drops to stand on (bilinear between the grid's points; `ground` where it is not loaded).
  function nearGround(lon, lat, ground) {
    var mPerLat = 111320, mPerLon = 111320 * Math.cos(lat * Math.PI / 180);
    var heights = [];
    for (var r = 0; r < NEAR_GRID; r++) {
      for (var c = 0; c < NEAR_GRID; c++) {
        var e = (c / (NEAR_GRID - 1) * 2 - 1) * NEAR_RADIUS_M, n = (r / (NEAR_GRID - 1) * 2 - 1) * NEAR_RADIUS_M;
        var h = heightAt(lon + e / mPerLon, lat + n / mPerLat);
        heights.push(h === null ? ground : h);
      }
    }
    return function (east, north) {
      var fc = (east / NEAR_RADIUS_M + 1) / 2 * (NEAR_GRID - 1), fr = (north / NEAR_RADIUS_M + 1) / 2 * (NEAR_GRID - 1);
      var c0 = Math.max(0, Math.min(NEAR_GRID - 2, Math.floor(fc))), r0 = Math.max(0, Math.min(NEAR_GRID - 2, Math.floor(fr)));
      var u = Math.max(0, Math.min(1, fc - c0)), v = Math.max(0, Math.min(1, fr - r0));
      var at = function (rr, cc) { return heights[rr * NEAR_GRID + cc]; };
      return (1 - v) * ((1 - u) * at(r0, c0) + u * at(r0, c0 + 1)) + v * ((1 - u) * at(r0 + 1, c0) + u * at(r0 + 1, c0 + 1));
    };
  }

  // NEAR_MAX_DROPS drops around (lon, lat), denser near the camera (as many per metre of distance
  // as far away: what the eye sees of a uniform rain), each on the terrain under it, ranked so that
  // NEAR_FULL_MM of rain shows them all; the same draws every time.
  // thin: the share of the drops the rain from the air shows (its `scale`, 1 unless a stormy window
  // holds more than MAX_DROPS): the near rain shows the same share.
  function buildNear(Cesium, lon, lat, ground, thin) {
    var n = NEAR_MAX_DROPS;
    var positions = new Float64Array(n * 12);
    var info = new Float32Array(n * 16);
    var indices = new Uint32Array(n * 6);
    var mPerLat = 111320, mPerLon = 111320 * Math.cos(lat * Math.PI / 180);
    var terrainAt = nearGround(lon, lat, ground);
    for (var k = 0; k < n; k++) {
      var r = 3 + (NEAR_RADIUS_M - 3) * random(k * 3.17 + 0.5);
      var a = 2 * Math.PI * random(k * 5.71 + 1.3);
      var east = r * Math.sin(a), north = r * Math.cos(a);
      var x = lon + east / mPerLon, y = lat + north / mPerLat;
      var h = terrainAt(east, north);
      var phase = random(k * 7.13 + 2.9);
      var speed = (7 + 2 * random(k * 2.37 + 4.1)) / NEAR_FALL_M; // falls per second: 7-9 m/s
      var rank = (k + 0.5) / n * NEAR_FULL_MM / thin;
      for (var corner = 0; corner < 4; corner++) {
        toEcef(x, y, h, positions, k * 12 + corner * 3);
        info.set([corner, phase, speed, rank], k * 16 + corner * 4);
      }
      indices.set([k * 4, k * 4 + 1, k * 4 + 2, k * 4 + 1, k * 4 + 3, k * 4 + 2], k * 6);
    }
    var material = new Cesium.Material({
      fabric: { uniforms: { time: 0.0, blend: 0.0, windE: 0.0, windN: 0.0 }, source: DROP_MATERIAL },
      translucent: true
    });
    var vs = sharedUniforms(material, NEAR_VS.replace(/RAIN3D_FALL/g, NEAR_FALL_M.toFixed(1))
      .replace(/RAIN3D_LENGTH_DIVISOR/g, NEAR_LENGTH_DIVISOR.toFixed(1)));
    return {
      drops: primitive(Cesium, { position: attribute(positions, 3, true), dropInfo: attribute(info, 4) },
        indices, positions, 4 /* TRIANGLES */, material, vs, DROP_FS),
      material: material,
      lon: lon,
      lat: lat,
      thin: thin
    };
  }

  // The rain (mm/h) of the area's cell under a point at the window's time, 0 outside the area.
  function rainUnder(answer, win, lon, lat) {
    var lons = answer.cells.lon, lats = answer.cells.lat;
    var shares = answer.cells.share || null;
    var spacing = answer.spacing_km || 1;
    var best = -1, bestD = Infinity;
    var kx = Math.cos(lat * Math.PI / 180);
    for (var i = 0; i < lons.length; i++) {
      var dx = (lons[i] - lon) * kx, dy = lats[i] - lat;
      var d = dx * dx + dy * dy;
      if (d < bestD) {
        bestD = d;
        best = i;
      }
    }
    if (best < 0 || Math.sqrt(bestD) * 111.2 > 0.75 * spacing || (shares && !(shares[best] > 0))) {
      return 0;
    }
    var i0 = Math.floor(win.pos), f = win.pos - i0;
    var a = win.hours[i0], b = win.hours[Math.min(i0 + 1, win.hours.length - 1)];
    return (a.byCell[best] || 0) * (1 - f) + (b.byCell[best] || 0) * f;
  }

  var lastCamera = null;

  // True once the camera has stayed within 2 m for 400 ms.
  function cameraStill(lon, lat, height) {
    var now = Date.now();
    var mPerLat = 111320, mPerLon = 111320 * Math.cos(lat * Math.PI / 180);
    if (!lastCamera || Math.hypot((lon - lastCamera.lon) * mPerLon, (lat - lastCamera.lat) * mPerLat,
      height - lastCamera.height) > 2) {
      lastCamera = { lon: lon, lat: lat, height: height, since: now };
      return false;
    }
    return now - lastCamera.since >= 400;
  }

  function updateNear(Cesium, answer, win, thin) {
    var carto = scene.camera.positionCartographic;
    var lon = carto.longitude * 180 / Math.PI, lat = carto.latitude * 180 / Math.PI;
    var ground = heightAt(lon, lat);
    if (ground === null || carto.height - ground > NEAR_MAX_EYE_M) {
      if (near && near.drops.show) {
        near.drops.show = false;
        repaint();
      }
      return;
    }
    var mPerLat = 111320, mPerLon = 111320 * Math.cos(lat * Math.PI / 180);
    var moved = near ? Math.hypot((lon - near.lon) * mPerLon, (lat - near.lat) * mPerLat) : Infinity;
    // Built again only once the camera has stopped (still for a moment): not during a flight, when
    // each rebuild would stop the picture for nothing.
    var still = cameraStill(lon, lat, carto.height);
    // Built again too when the rain from the air was thinned differently (a new window).
    var rethin = near && Math.abs(near.thin - thin) > 0.01;
    if ((moved > NEAR_MOVE_M && still || rethin) && Date.now() - nearBuiltAt > 1000) {
      removeNear();
      near = buildNear(Cesium, lon, lat, ground, thin);
      near.scene = scene;
      scene.primitives.add(near.drops);
      nearBuiltAt = Date.now();
    }
    if (!near) {
      return;
    }
    var mm = rainUnder(answer, win, lon, lat);
    if (!near.drops.show || Math.abs(near.material.uniforms.blend - mm) > 0.01) {
      near.drops.show = true;
      near.material.uniforms.blend = mm;
      repaint();
    }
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
      // The last Sunday of October: the clocks go back from 03:00 summer time to 02:00 winter time.
      from += " summer time";
      to += " winter time";
    }
    var model = hour.source === "model";
    var when = "Falling rain, " + localDate(hour.ms) + " " + from + "–" + to + " (Luxembourg)" +
      (answer.live ? ", newest hour" : "");
    // 2026-12-03: an hour still to come is the forecast (DWD ICON via Open-Meteo, about 7 days
    // ahead); a past hour without stations is the model rain (ERA5, or ICON until ERA5 has it).
    var source = hour.forecast
      ? " Forecast rain (DWD ICON via Open-Meteo), one value per sub-catchment: forecast, not measured."
      : model
        ? " Model rain (" + (hour.quality === "provisional" ? "DWD ICON until ERA5 has it" : "ERA5") +
          "), one value per sub-catchment: not measured."
        : " Measured by the 30 ASTA stations.";
    if (answer.area && answer.area.label) {
      source = " Shown for " + answer.area.label + (answer.area.mode === "aoi" ? " (area of interest)" : "") +
        "." + source;
    }
    if (!wet) {
      return when + ": dry." + source;
    }
    // Areas in km²: a cell partly in the area counts with its part inside (2026-12-02).
    var shares = answer.cells.share;
    function km2(indices) {
      var sum = 0;
      indices.forEach(function (index) { sum += shares ? shares[index] : 1; });
      return sum * Math.pow(answer.spacing_km || 1, 2);
    }
    var all = shares ? km2(shares.map(function (_, index) { return index; })) : answer.cells.lon.length;
    var wetKm2 = km2(hour.i);
    var heavyKm2 = km2(hour.i.filter(function (index, j) { return hour.mm[j] >= 10; }));
    return when + ": wet over " + wetKm2.toFixed(wetKm2 < 10 ? 1 : 0) + " of " + all.toFixed(all < 10 ? 1 : 0) +
      " km², up to " + max.toFixed(1) + " mm/h (" + className(max) + ")" +
      (heavy ? ", heavy over " + heavyKm2.toFixed(heavyKm2 < 10 ? 1 : 0) + " km²" : "") + "." + source +
      " More drops = more rain; heights not to scale.";
  }

  var lastNote = "";
  var broken = false;
  var noteElement = null;

  // The ground in one line (2026-12-06): soil wetter or drier than usual for the time of year,
  // snow, air temperature, for the area and the day shown (GET /weather/ground.json). Asked once
  // per day and area; not a map layer - it explains why the same rain floods one week and not
  // the next.
  var groundElement = null;
  var groundAnswers = {};
  var groundShown = null;

  function isoLocalDay(ms) {
    // en-CA formats dates as YYYY-MM-DD.
    return new Date(ms).toLocaleDateString("en-CA", { timeZone: "Europe/Luxembourg" });
  }

  function setGround(text) {
    if (groundElement && groundElement.textContent !== text) {
      groundElement.textContent = text;
    }
  }

  function showGround(ms) {
    var day = isoLocalDay(ms);
    var key = day + "|" + (area ? area.key : "");
    if (groundShown === key) {
      return;
    }
    groundShown = key;
    if (groundAnswers[key]) {
      setGround(groundAnswers[key]);
      return;
    }
    fetch(BACKEND_URL + "/weather/ground.json?day=" + day)
      .then(function (response) { return response.ok ? response.json() : null; })
      .then(function (answer) {
        if (answer && answer.text) {
          groundAnswers[key] = answer.text;
          if (groundShown === key) {
            setGround(answer.text);
          }
        }
      })
      .catch(function () { /* the line is extra: leave it as it was */ });
  }

  // The river in one line (Lagloire, 2026-12-07): the measured and the river model's daily level
  // at the gauges whose rating curve is good, and where the model takes the river in the next
  // days (GET /weather/river.json). Asked once per day shown; for today, once an hour, as the
  // gauges measure every 15 minutes.
  var riverElement = null;
  var riverAnswers = {};
  var riverShown = null;

  function setRiver(text) {
    if (riverElement && riverElement.textContent !== text) {
      riverElement.textContent = text;
    }
  }

  function showRiver(ms) {
    var day = isoLocalDay(ms);
    var key = day === isoLocalDay(Date.now()) ? day + "|" + new Date().getHours() : day;
    if (riverShown === key) {
      return;
    }
    riverShown = key;
    if (riverAnswers[key] !== undefined) {
      setRiver(riverAnswers[key]);
      return;
    }
    fetch(BACKEND_URL + "/weather/river.json?day=" + day)
      .then(function (response) { return response.ok ? response.json() : null; })
      .then(function (answer) {
        if (answer && typeof answer.text === "string") {
          riverAnswers[key] = answer.text;
          if (riverShown === key) {
            setRiver(answer.text);
          }
        }
      })
      .catch(function () { /* the line is extra: leave it as it was */ });
  }
  // Stand on the Red Bridge (Lagloire, 2026-12-07; the teacher's request): the camera at eye
  // height on the Grand Duchess Charlotte Bridge, 74 m above the Alzette in Pfaffenthal (bridge
  // authorities' figure), looking up or down the valley - to watch the water rise during a replay.
  // The height comes from the Pfaffenthal gauge, 250 m upstream: the water at its gauge zero on
  // the twin's 3D terrain (GET /water-level/gauges.json); the valley's direction from it too.
  var RED_BRIDGE = { lon: 6.131408, lat: 49.617742, aboveRiverM: 74.0, eyeM: 1.7 };
  var bridgeGauge = null;

  function standOnRedBridge(lookUpstream) {
    var t = findTerria();
    var scene = t && t.cesium && t.cesium.scene;
    if (!scene) {
      return;
    }
    pfaffenthalGauge().then(function (g) {
      // Without the gauge: the lowest terrain around the mid-span is the valley floor.
      var river = g ? g.height_m : lowestAround(scene, RED_BRIDGE.lon, RED_BRIDGE.lat);
      if (typeof river !== "number" || !isFinite(river)) {
        river = DEFAULT_GROUND_M;
      }
      var downstream = g ? g.heading_deg : 15.0;
      var heading = (lookUpstream ? downstream + 180.0 : downstream) % 360.0;
      var eye = [0, 0, 0];
      toEcef(RED_BRIDGE.lon, RED_BRIDGE.lat, river + RED_BRIDGE.aboveRiverM + RED_BRIDGE.eyeM, eye, 0);
      scene.camera.flyTo({
        destination: { x: eye[0], y: eye[1], z: eye[2] },
        orientation: { heading: heading * Math.PI / 180, pitch: -28 * Math.PI / 180, roll: 0 },
        duration: 3
      });
    });
  }

  function lowestAround(scene, lon, lat) {
    var lowest = Infinity;
    for (var r = 60; r <= 140; r += 40) {
      for (var a = 0; a < 360; a += 30) {
        var dLat = r * Math.cos(a * Math.PI / 180) / 111320;
        var dLon = r * Math.sin(a * Math.PI / 180) / (111320 * Math.cos(lat * Math.PI / 180));
        var h;
        try {
          h = scene.globe.getHeight({ longitude: (lon + dLon) * Math.PI / 180, latitude: (lat + dLat) * Math.PI / 180, height: 0 });
        } catch (e) {
          h = undefined;
        }
        if (typeof h === "number" && isFinite(h) && h < lowest) {
          lowest = h;
        }
      }
    }
    return lowest;
  }

  function pfaffenthalGauge() {
    return bridgeGauge ? Promise.resolve(bridgeGauge) :
      fetch(BACKEND_URL + "/water-level/gauges.json")
        .then(function (response) { return response.ok ? response.json() : { gauges: [] }; })
        .then(function (data) {
          bridgeGauge = (data.gauges || []).find(function (g) { return /pfaffenthal/i.test(g.name); }) || null;
          return bridgeGauge;
        })
        .catch(function () { return null; });
  }

  // Lagloire, 2026-12-10: by the river in Pfaffenthal, at the gauge 250 m upstream of the Red Bridge,
  // a few metres up the bank, looking downstream at the bridge: from here a rise of the water is seen
  // against the banks and the houses (from the deck, 74 m up, a 2 m rise looks small).
  function standByTheRiver() {
    var t = findTerria();
    var scene = t && t.cesium && t.cesium.scene;
    if (!scene) {
      return;
    }
    pfaffenthalGauge().then(function (g) {
      if (!g || typeof g.lon !== "number") {
        return;
      }
      var mPerLat = 111320, mPerLon = 111320 * Math.cos(g.lat * Math.PI / 180);
      // To the bank: the side whose ground is lower 8 m away (more open), the eye 1.7 m above it.
      var best = null;
      [90, -90].forEach(function (turn) {
        var a = (g.heading_deg + turn) * Math.PI / 180;
        var lon = g.lon + 8 * Math.sin(a) / mPerLon, lat = g.lat + 8 * Math.cos(a) / mPerLat;
        var h;
        try {
          h = scene.globe.getHeight({ longitude: lon * Math.PI / 180, latitude: lat * Math.PI / 180, height: 0 });
        } catch (e) {
          h = undefined;
        }
        if (typeof h !== "number" || !isFinite(h)) {
          h = g.height_m + 2;
        }
        if (!best || h < best.h) {
          best = { lon: lon, lat: lat, h: h };
        }
      });
      var east = (RED_BRIDGE.lon - best.lon) * mPerLon, north = (RED_BRIDGE.lat - best.lat) * mPerLat;
      var eye = [0, 0, 0];
      toEcef(best.lon, best.lat, Math.max(best.h + 1.7, g.height_m + 3), eye, 0);
      scene.camera.flyTo({
        destination: { x: eye[0], y: eye[1], z: eye[2] },
        orientation: { heading: Math.atan2(east, north), pitch: 8 * Math.PI / 180, roll: 0 },
        duration: 3
      });
    });
  }

  // Lagloire, 2026-12-10 (the teacher's request: stand on a bridge and see it flooded): on the
  // Stierchen, the low footbridge of the Grund (km 37.3, its deck about 2.5 m above the usual water),
  // in the middle of its deck as the 3D bridges draw it, 1.7 m up, looking upstream along the river
  // towards the Abbaye de Neumuenster. Replay a flood day and the water reaches the deck.
  var ABBEY = { lon: 6.1376, lat: 49.6093 };

  function standOnStierchen() {
    var t = findTerria();
    var scene = t && t.cesium && t.cesium.scene;
    if (!scene) {
      return;
    }
    var data = bridgesData ? Promise.resolve(bridgesData) :
      fetch(BACKEND_URL + "/weather/bridges.json")
        .then(function (response) { return response.ok ? response.json() : null; })
        .catch(function () { return null; });
    data.then(function (d) {
      var bridge = d && (d.bridges || []).find(function (b) { return /stierchen/i.test(b.name); });
      var deck = bridge && (d.decks || []).find(function (x) { return x.b === bridge.id; });
      if (!deck || deck.line.length < 6) {
        return;
      }
      var line = deck.line, n = line.length / 3, m = Math.floor(n / 2);
      var lon = line[3 * m], lat = line[3 * m + 1], h = line[3 * m + 2];
      var mPerLat = 111320, mPerLon = 111320 * Math.cos(lat * Math.PI / 180);
      var deckHeading = Math.atan2((line[3 * n - 3] - line[0]) * mPerLon, (line[3 * n - 2] - line[1]) * mPerLat);
      // Along the river: across the deck, on the side of the abbey.
      var toAbbey = Math.atan2((ABBEY.lon - lon) * mPerLon, (ABBEY.lat - lat) * mPerLat);
      var heading = [deckHeading + Math.PI / 2, deckHeading - Math.PI / 2].reduce(function (best, a) {
        return Math.cos(a - toAbbey) > Math.cos(best - toAbbey) ? a : best;
      });
      var eye = [0, 0, 0];
      toEcef(lon, lat, h + 1.7, eye, 0);
      scene.camera.flyTo({
        destination: { x: eye[0], y: eye[1], z: eye[2] },
        orientation: { heading: heading, pitch: -10 * Math.PI / 180, roll: 0 },
        duration: 3
      });
    });
  }

  // ---------------------------------------------------------------------------------------------
  // 3D bridges (Lagloire, 2026-12-10). The twin's terrain is bare earth (the laser survey removes
  // bridges, and must: the water flows under them), so a bridge was only the aerial photo of its
  // deck lying on the valley floor. GET /weather/bridges.json (eddie_weather.bridges) gives the
  // bridges over the Alzette found in OpenStreetMap: decks at the height of the roads at both ends,
  // piers (a likeness, not surveyed) and the Red Bridge's inclined legs; drawn here as one opaque
  // primitive on top of the terrain. The terrain and the water do not change.
  // ---------------------------------------------------------------------------------------------
  var BRIDGES_DEMO_ONLY = true; // the stretch where the twin draws the water (km 35-50)
  var BRIDGE_COLOURS = { red: [0.66, 0.13, 0.10], road: [0.76, 0.74, 0.70], rail: [0.50, 0.49, 0.47], foot: [0.64, 0.57, 0.47] };
  var PIER_COLOUR = [0.66, 0.64, 0.60];
  var bridgesOn = true;
  try {
    bridgesOn = window.localStorage.getItem("eddie-bridges3d") !== "off";
  } catch (e) {
    bridgesOn = true;
  }
  var bridgesData = null;
  var bridgesAsked = 0;
  var bridgesBuilt = null; // { primitive, scene, count }
  var bridgesBox = null;
  var bridgesText = null;
  var bridgesNote = "3D bridges: loading…";

  var BRIDGE_VS = [
    "in vec3 position3DHigh;",
    "in vec3 position3DLow;",
    "in float batchId;",
    "in vec3 bridgeNormal;",
    "in vec3 bridgeColour;",
    "out vec3 v_normalEC;",
    "out vec3 v_positionEC;",
    "out vec3 v_colour;",
    "void main() {",
    "  vec4 p = czm_computePosition();",
    "  v_positionEC = (czm_modelViewRelativeToEye * p).xyz;",
    "  v_normalEC = czm_normal * bridgeNormal;",
    "  v_colour = bridgeColour;",
    "  gl_Position = czm_modelViewProjectionRelativeToEye * p;",
    "}"
  ].join("\n");

  // Lit from the eye and from the sun, so the faces read in any light (a night replay too).
  var BRIDGE_FS = [
    "in vec3 v_normalEC;",
    "in vec3 v_positionEC;",
    "in vec3 v_colour;",
    "void main() {",
    "  vec3 toEye = normalize(-v_positionEC);",
    "  vec3 n = normalize(v_normalEC);",
    "  n = dot(n, toEye) < 0.0 ? -n : n;",
    "  float head = dot(n, toEye);",
    "  float sun = max(dot(n, normalize(czm_sunDirectionEC)), 0.0);",
    "  out_FragColor = vec4(v_colour * (0.34 + 0.36 * head + 0.38 * sun), 1.0);",
    "}"
  ].join("\n");

  function ecef(lon, lat, h) {
    var out = [0, 0, 0];
    toEcef(lon, lat, h, out, 0);
    return out;
  }

  function sub(a, b) { return [a[0] - b[0], a[1] - b[1], a[2] - b[2]]; }
  function add3(a, b, s) { return [a[0] + b[0] * s, a[1] + b[1] * s, a[2] + b[2] * s]; }
  function cross(a, b) { return [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]; }
  function unit3(a) {
    var n = Math.sqrt(a[0] * a[0] + a[1] * a[1] + a[2] * a[2]);
    return n > 0 ? [a[0] / n, a[1] / n, a[2] / n] : [0, 0, 1];
  }
  function upAt(lon, lat) {
    var l = lon * Math.PI / 180, p = lat * Math.PI / 180;
    return [Math.cos(p) * Math.cos(l), Math.cos(p) * Math.sin(l), Math.sin(p)];
  }

  // Flat-shaded quads: four corners in order, one normal and colour each.
  function BridgeMesh() {
    this.positions = [];
    this.normals = [];
    this.colours = [];
    this.indices = [];
  }

  BridgeMesh.prototype.quad = function (a, b, c, d, colour) {
    var n = unit3(cross(sub(b, a), sub(d, a)));
    var first = this.positions.length / 3;
    var self = this;
    [a, b, c, d].forEach(function (p) {
      self.positions.push(p[0], p[1], p[2]);
      self.normals.push(n[0], n[1], n[2]);
      self.colours.push(colour[0], colour[1], colour[2]);
    });
    this.indices.push(first, first + 1, first + 2, first, first + 2, first + 3);
  };

  // A box between two rings of four corners (ring a: the start, ring b: the end), with its two ends.
  BridgeMesh.prototype.prism = function (ringA, ringB, colour, capA, capB) {
    for (var j = 0; j < 4; j++) {
      var k = (j + 1) % 4;
      this.quad(ringA[j], ringA[k], ringB[k], ringB[j], colour);
    }
    if (capA) {
      this.quad(ringA[0], ringA[1], ringA[2], ringA[3], colour);
    }
    if (capB) {
      this.quad(ringB[0], ringB[1], ringB[2], ringB[3], colour);
    }
  };

  // A deck: the line of its top (lon, lat, height), swept as a slab with a parapet on each side.
  function addDeck(mesh, deck) {
    var line = deck.line;
    var count = line.length / 3;
    if (count < 2) {
      return;
    }
    var centres = [], ups = [];
    for (var i = 0; i < count; i++) {
      centres.push(ecef(line[3 * i], line[3 * i + 1], line[3 * i + 2]));
      ups.push(upAt(line[3 * i], line[3 * i + 1]));
    }
    var sides = centres.map(function (c, i) {
      var along = unit3(sub(centres[Math.min(i + 1, count - 1)], centres[Math.max(i - 1, 0)]));
      return unit3(cross(ups[i], along)); // to the left, level
    });
    var half = deck.w / 2, wall = Math.min(0.3, half / 4);
    var colour = BRIDGE_COLOURS[deck.kind] || BRIDGE_COLOURS.road;
    var light = colour.map(function (v) { return Math.min(1, v * 1.12); });
    var shapes = [[-half, half, -deck.t, 0, colour]]; // the slab (or a girder)
    if (deck.rail > 0) { // the parapets
      shapes.push([half - wall, half, 0, deck.rail, light], [-half, -half + wall, 0, deck.rail, light]);
    }
    shapes.forEach(function (s) {
      var rings = centres.map(function (c, i) {
        var at = function (y, z) { return add3(add3(c, sides[i], y), ups[i], z); };
        return [at(s[0], s[2]), at(s[1], s[2]), at(s[1], s[3]), at(s[0], s[3])];
      });
      for (var i = 0; i + 1 < rings.length; i++) {
        mesh.prism(rings[i], rings[i + 1], s[4], i === 0, i + 2 === rings.length);
      }
    });
  }

  // A pier: a box from the ground to the deck's underside, turned along the bridge.
  function addPier(mesh, p) {
    var l = p.lon * Math.PI / 180, f = p.lat * Math.PI / 180, hd = p.heading * Math.PI / 180;
    var east = [-Math.sin(l), Math.cos(l), 0];
    var north = [-Math.sin(f) * Math.cos(l), -Math.sin(f) * Math.sin(l), Math.cos(f)];
    var along = add3(add3([0, 0, 0], east, Math.sin(hd)), north, Math.cos(hd));
    var across = add3(add3([0, 0, 0], east, Math.cos(hd)), north, -Math.sin(hd));
    var ring = function (h) {
      var c = ecef(p.lon, p.lat, h);
      var at = function (a, b) { return add3(add3(c, along, a * p.along / 2), across, b * p.across / 2); };
      return [at(-1, -1), at(1, -1), at(1, 1), at(-1, 1)];
    };
    mesh.prism(ring(p.bottom), ring(p.top), PIER_COLOUR, true, true);
  }

  // An inclined leg (the Red Bridge's): a square bar from the deck (a) to its foot (z).
  function addLeg(mesh, g) {
    var top = ecef(g.a[0], g.a[1], g.a[2]), foot = ecef(g.z[0], g.z[1], g.z[2]);
    var axis = unit3(sub(foot, top));
    var side = unit3(cross(axis, upAt(g.a[0], g.a[1])));
    if (!isFinite(side[0]) || Math.abs(side[0]) + Math.abs(side[1]) + Math.abs(side[2]) < 1e-6) {
      side = [-Math.sin(g.a[0] * Math.PI / 180), Math.cos(g.a[0] * Math.PI / 180), 0];
    }
    var other = unit3(cross(axis, side));
    var ring = function (c) {
      var at = function (a, b) { return add3(add3(c, side, a * g.size / 2), other, b * g.size / 2); };
      return [at(-1, -1), at(1, -1), at(1, 1), at(-1, 1)];
    };
    mesh.prism(ring(top), ring(foot), BRIDGE_COLOURS.red, true, true);
  }

  function buildBridges(Cesium, data) {
    var shown = {};
    (data.bridges || []).forEach(function (b) {
      if (!BRIDGES_DEMO_ONLY || b.demo) {
        shown[b.id] = b;
      }
    });
    var mesh = new BridgeMesh();
    (data.decks || []).forEach(function (d) { if (shown[d.b]) { addDeck(mesh, d); } });
    (data.piers || []).forEach(function (p) { if (shown[p.b]) { addPier(mesh, p); } });
    (data.legs || []).forEach(function (g) { if (shown[g.b]) { addLeg(mesh, g); } });
    if (!mesh.indices.length) {
      return null;
    }
    var positions = new Float64Array(mesh.positions);
    return {
      count: Object.keys(shown).length,
      primitive: new Cesium.Primitive({
        geometryInstances: new Cesium.GeometryInstance({
          geometry: new Cesium.Geometry({
            attributes: {
              position: attribute(positions, 3, true),
              bridgeNormal: attribute(new Float32Array(mesh.normals), 3),
              bridgeColour: attribute(new Float32Array(mesh.colours), 3)
            },
            indices: new Uint32Array(mesh.indices),
            primitiveType: 4, // TRIANGLES
            boundingSphere: Cesium.BoundingSphere.fromVertices(positions)
          }),
          id: "eddie-bridges3d"
        }),
        appearance: new Cesium.Appearance({
          translucent: false,
          closed: false,
          vertexShaderSource: BRIDGE_VS,
          fragmentShaderSource: BRIDGE_FS,
          renderState: Cesium.Appearance.getDefaultRenderState(false, false)
        }),
        allowPicking: false,
        asynchronous: false,
        compressVertices: false,
        vertexCacheOptimize: false,
        interleave: false
      })
    };
  }

  function removeBridges() {
    if (bridgesBuilt && bridgesBuilt.scene && !bridgesBuilt.scene.isDestroyed()) {
      bridgesBuilt.scene.primitives.remove(bridgesBuilt.primitive);
    }
    bridgesBuilt = null;
  }

  function setBridgesNote(text) {
    bridgesNote = text;
    if (bridgesText && bridgesText.textContent !== text) {
      bridgesText.textContent = text;
    }
  }

  function tickBridges() {
    var t = findTerria();
    var current = t && t.cesium && t.cesium.scene;
    if (bridgesBuilt && bridgesBuilt.scene !== current) {
      removeBridges();
    }
    if (!bridgesOn) {
      removeBridges();
      setBridgesNote("3D bridges: off.");
      return;
    }
    if (!current || current.mode !== 3) {
      removeBridges();
      setBridgesNote("3D bridges: switch the map to 3D to see them.");
      return;
    }
    if (!bridgesData) {
      if (Date.now() - bridgesAsked > 60000) {
        bridgesAsked = Date.now();
        fetch(BACKEND_URL + "/weather/bridges.json")
          .then(function (response) { return response.ok ? response.json() : null; })
          .then(function (data) {
            if (data) {
              bridgesData = data;
            } else {
              setBridgesNote("3D bridges: not made yet on this twin.");
            }
          })
          .catch(function () { setBridgesNote("3D bridges: the backend did not answer; trying again in a minute."); });
      }
      return;
    }
    if (bridgesBuilt) {
      return;
    }
    var Cesium = cesiumClasses();
    if (!Cesium) {
      setBridgesNote("3D bridges: not available (the map's 3D engine was not found).");
      return;
    }
    var next = buildBridges(Cesium, bridgesData);
    if (!next) {
      setBridgesNote("3D bridges: none to draw.");
      return;
    }
    current.primitives.add(next.primitive);
    next.scene = current;
    bridgesBuilt = next;
    setBridgesNote("3D bridges: " + next.count + " bridges over the Alzette" +
      (BRIDGES_DEMO_ONLY ? ", km " + (bridgesData.demo_km || [35, 50]).join("–") : "") + ".");
    repaint();
  }

  function setBridgesOn(on) {
    bridgesOn = !!on;
    try {
      window.localStorage.setItem("eddie-bridges3d", bridgesOn ? "on" : "off");
    } catch (e) {
      // Not remembered: on again on the next visit.
    }
    tickBridges();
    repaint();
  }

  function bridgeButton(text, onClick, first) {
    var button = document.createElement("button");
    button.type = "button";
    button.textContent = text;
    button.style.cssText = "margin-left:" + (first ? "0" : "4px") + ";padding:1px 6px;cursor:pointer;" +
      "border:1px solid rgba(255,255,255,0.4);border-radius:3px;background:transparent;color:inherit;font:inherit";
    button.addEventListener("click", onClick);
    return button;
  }

  function bridgeRow() {
    var box = document.createElement("div");
    box.id = "eddie-bridges";
    box.style.margin = "6px 0 2px";
    var row = document.createElement("div");
    row.id = "eddie-red-bridge";
    row.title = "Stand on the Grand Duchess Charlotte Bridge (Red Bridge), 74 m above the Alzette in Pfaffenthal, " +
      "or by the river below it. The 3D water is drawn only inside the area chosen in the AOI panel: choose one " +
      "with km 35, turn the water surface on, replay a flood day (e.g. 14/07/2021) and press play.";
    row.appendChild(document.createTextNode("Red Bridge: "));
    row.appendChild(bridgeButton("look upstream", function () { standOnRedBridge(true); }, true));
    row.appendChild(bridgeButton("look downstream", function () { standOnRedBridge(false); }, false));
    row.appendChild(bridgeButton("by the river", standByTheRiver, false));
    box.appendChild(row);
    var grund = document.createElement("div");
    grund.style.marginTop = "4px";
    grund.title = "Stand on the Stierchen, the low footbridge of the Grund (about 2.5 m above the usual water), " +
      "looking upstream towards the Abbaye de Neumunster. Replay a flood day with the water surface on.";
    grund.appendChild(document.createTextNode("Grund: "));
    grund.appendChild(bridgeButton("stand on the Stierchen", standOnStierchen, true));
    box.appendChild(grund);
    var label = document.createElement("label");
    label.style.cssText = "display:flex;align-items:center;gap:6px;margin-top:4px";
    label.title = "The bridges over the Alzette, drawn on top of the terrain (which has none: the water flows " +
      "under them). From OpenStreetMap; each deck at the height of its road at both ends; piers a likeness, " +
      "not surveyed; the Red Bridge after its published size (main span 234 m, legs 39-41 m).";
    var tick3d = document.createElement("input");
    tick3d.type = "checkbox";
    tick3d.checked = bridgesOn;
    tick3d.addEventListener("change", function () { setBridgesOn(tick3d.checked); });
    label.appendChild(tick3d);
    label.appendChild(document.createTextNode("3D bridges"));
    box.appendChild(label);
    bridgesText = document.createElement("div");
    bridgesText.id = "eddie-bridges-note";
    bridgesText.style.opacity = "0.85";
    bridgesText.textContent = bridgesNote;
    box.appendChild(bridgesText);
    bridgesBox = box;
    return box;
  }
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
      hideAll();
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
      hideAll();
      note(enabled ? "Falling rain: shown with the rain layer, on the 3D map." : "Falling rain: off.");
      return;
    }
    if (!enabled) {
      hideAll();
      note("Falling rain: off.");
      return;
    }
    if (!scene || scene.mode !== 3) {
      hideAll();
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
      hideAll();
      note("Falling rain: " + answer.message);
      return;
    }
    var ms = clock ? clock.current : Date.now();
    var pair = hoursAt(answer, ms);
    if (!pair) {
      hideAll();
      note("Falling rain: no rain stored for this time yet (stations: last 366 days; model rain: the years the backfill has reached).");
      return;
    }
    // B: built again only when the clock leaves the window of hours the drops carry, or to place
    // them on the terrain once it has loaded - but not while a replay plays fast (then at the next
    // window, which reads the heights loaded meanwhile).
    var win = windowAt(answer, ms, built && built.window);
    var key = win.key;
    if (key !== shown) {
      refines = 0;
    }
    var fast = clock && clock.playing && Math.abs(clock.multiplier || 1) > 60;
    var refine = !fast && groundMissing > 0 && refines < 5 && Date.now() > refineAt;
    if (key !== shown || refine) {
      refines += key === shown ? 1 : 0;
      remove();
      groundMissing = 0;
      var next = build(Cesium, answer, win.hours, groundOf);
      if (next) {
        scene.primitives.add(next.drops);
        scene.primitives.add(next.clouds);
        built = next;
        built.window = { query: win.query, start: win.start };
        built.dropMaterial.uniforms.blend = -1; // set below, with a repaint
      }
      shown = key;
      // The terrain may not be loaded yet: build again later with its heights.
      refineAt = Date.now() + 3000;
    }
    if (built && built.dropMaterial.uniforms.blend !== win.pos) {
      built.dropMaterial.uniforms.blend = win.pos;
      built.cloudMaterial.uniforms.blend = win.pos;
      built.dropMaterial.uniforms.time = REDUCED ? 0.37 : built.dropMaterial.uniforms.time;
      repaint();
    }
    updateNear(Cesium, answer, win, built && built.scale > 0 ? built.scale : 1);
    applyWind(answer, ms);
    note(describe(pair, answer) + windShown.text);
    showGround(pair.blend < 0.5 ? pair.a.ms : pair.b.ms);
    showRiver(pair.blend < 0.5 ? pair.a.ms : pair.b.ms);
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

  // ---------------------------------------------------------------------------------------------
  // Wind: the hourly 10 m wind at the centre of the area, around the time shown (see WIND_*).
  // ---------------------------------------------------------------------------------------------
  var winds = {}; // "day|lon|lat" -> { times (ms), u, v (m/s towards east, north), source }
  var windAsked = {};
  var windShown = { e: 0, n: 0, text: "" };

  function windCentre(answer) {
    var lons = answer.cells.lon, lats = answer.cells.lat;
    if (!lons || !lons.length) {
      return null;
    }
    var x = 0, y = 0;
    for (var i = 0; i < lons.length; i++) {
      x += lons[i];
      y += lats[i];
    }
    // Rounded, so the same area asks the same thing (ERA5 is ~30 km anyway).
    return { lon: Math.round(x / lons.length * 20) / 20, lat: Math.round(y / lats.length * 20) / 20 };
  }

  function utcDay(ms) {
    return new Date(ms).toISOString().slice(0, 10);
  }

  function loadWind(key, day, centre) {
    if (winds[key] || windAsked[key]) {
      return;
    }
    windAsked[key] = true;
    var dayMs = Date.parse(day + "T00:00:00Z");
    var recent = Date.now() - dayMs < WIND_RECENT_DAYS * DAY;
    var url = (recent ? WIND_FORECAST_URL : WIND_ARCHIVE_URL) + "?latitude=" + centre.lat + "&longitude=" + centre.lon +
      "&start_date=" + utcDay(dayMs - DAY) + "&end_date=" + utcDay(dayMs + DAY) +
      "&hourly=wind_speed_10m,wind_direction_10m&wind_speed_unit=ms&timeformat=unixtime&timezone=GMT";
    fetch(url).then(function (response) {
      if (!response.ok) {
        throw new Error("HTTP " + response.status);
      }
      return response.json();
    }).then(function (data) {
      var hourly = data && data.hourly;
      var out = { times: [], u: [], v: [], source: recent ? "forecast model" : "ERA5" };
      (hourly && hourly.time || []).forEach(function (t, i) {
        var speed = hourly.wind_speed_10m[i], from = hourly.wind_direction_10m[i];
        if (typeof speed === "number" && typeof from === "number") {
          out.times.push(t * 1000);
          out.u.push(-speed * Math.sin(from * Math.PI / 180)); // blowing towards the east
          out.v.push(-speed * Math.cos(from * Math.PI / 180)); // towards the north
        }
      });
      winds[key] = out;
    }).catch(function () {
      // Asked again after a minute; meanwhile the rain falls straight.
      setTimeout(function () { delete windAsked[key]; }, RETRY_MS);
    });
  }

  // The wind at ms (m/s towards east and north, between the hours), or null while not loaded.
  function windAt(answer, ms) {
    var centre = windCentre(answer);
    if (!centre) {
      return null;
    }
    var day = utcDay(ms);
    var key = day + "|" + centre.lon + "|" + centre.lat;
    loadWind(key, day, centre);
    var w = winds[key];
    if (!w || !w.times.length) {
      return null;
    }
    var i = 0;
    while (i < w.times.length - 1 && w.times[i + 1] <= ms) {
      i++;
    }
    var j = Math.min(i + 1, w.times.length - 1);
    var f = j > i ? Math.max(0, Math.min(1, (ms - w.times[i]) / (w.times[j] - w.times[i]))) : 0;
    return { e: w.u[i] * (1 - f) + w.u[j] * f, n: w.v[i] * (1 - f) + w.v[j] * f, source: w.source };
  }

  var COMPASS = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE", "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"];

  // The wind on the drops (far and near) and its line in the note.
  function applyWind(answer, ms) {
    var w = windAt(answer, ms);
    var e = w ? w.e : 0, n = w ? w.n : 0;
    var speed = Math.hypot(e, n);
    var from = (Math.atan2(-e, -n) * 180 / Math.PI + 360) % 360;
    windShown = {
      e: e, n: n,
      text: !w ? " Wind: loading (the rain falls straight meanwhile)." : speed < 0.5
        ? " Wind: calm (" + w.source + "), the rain falls straight."
        : " Wind: " + speed.toFixed(1) + " m/s from the " + COMPASS[Math.round(from / 22.5) % 16] + " (" + w.source +
          ", 10 m above the ground), the rain leans with it."
    };
    [built && built.dropMaterial, near && near.material].forEach(function (material) {
      if (material && (Math.abs(material.uniforms.windE - e) > 0.01 || Math.abs(material.uniforms.windN - n) > 0.01)) {
        material.uniforms.windE = e;
        material.uniforms.windN = n;
        repaint();
      }
    });
  }

  var lastRainFrame = 0;

  function animate(now) {
    if (!REDUCED && (built || (near && near.drops.show)) && now - lastRainFrame >= 1000 / RAIN_FPS - 2) {
      lastRainFrame = now;
      // Seconds, kept small for the shader's precision.
      var seconds = ((Date.now() - startedMs) / 1000) % 1000;
      if (built) {
        built.dropMaterial.uniforms.time = seconds;
      }
      if (near) {
        near.material.uniforms.time = seconds;
      }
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
    // The area the rain is shown for (the AOI panel chooses it): the 2D layer and the drops follow it.
    var areaRow = document.createElement("div");
    areaRow.id = "eddie-rain-area";
    areaRow.style.margin = "4px 0";
    areaRow.title = "The rain is shown only inside the area of interest chosen in the AOI panel, the same " +
      "area as the buildings: no rain upstream or outside it.";
    areaText = areaRow;
    areaRow.textContent = "Rain shown for: " + (area ? areaLabel(area) : "...");
    box.appendChild(label);
    // The texts (area, rain, ground, river) fold away (2026-12-09): closed by default, the choice is kept.
    var details = document.createElement("details");
    details.id = "eddie-rain-details";
    details.style.marginTop = "4px";
    details.open = window.localStorage.getItem("eddie-rain-details") === "open";
    details.addEventListener("toggle", function () {
      window.localStorage.setItem("eddie-rain-details", details.open ? "open" : "closed");
    });
    var summary = document.createElement("summary");
    summary.textContent = "Rain, ground and river now";
    summary.style.cursor = "pointer";
    summary.style.fontWeight = "600";
    details.appendChild(summary);
    details.appendChild(areaRow);
    box.appendChild(details);
    noteElement = document.createElement("div");
    noteElement.id = "eddie-rain3d-note";
    noteElement.textContent = lastNote;
    details.appendChild(noteElement);
    groundElement = document.createElement("div");
    groundElement.id = "eddie-ground-note";
    groundElement.style.marginTop = "4px";
    groundElement.title = "Soil water of the top metre (ERA5-Land) against the same time of year in 1991-2020, " +
      "snow on the ground (snow routine of the river model) and air temperature, for the area shown.";
    groundElement.textContent = groundShown && groundAnswers[groundShown] ? groundAnswers[groundShown] : "";
    details.appendChild(groundElement);
    riverElement = document.createElement("div");
    riverElement.id = "eddie-river-note";
    riverElement.style.marginTop = "4px";
    riverElement.title = "Daily mean water levels (m above the gauge zero): measured by the AGE gauges, and the " +
      "river model's flow turned into a level with each gauge's rating curve (fitted on 2017-2021). Only " +
      "gauges whose curve holds for floods are listed. Daily means: a flash flood peaks higher within the day.";
    riverElement.textContent = riverShown && riverAnswers[riverShown] ? riverAnswers[riverShown] : "";
    details.appendChild(riverElement);
    box.appendChild(bridgeRow());
    box.appendChild(climateSection());
    info.parentNode.insertBefore(box, info.nextSibling);
  }

  // Climate around 2050 (2026-12-03): how much wetter or drier, and warmer, the seasons get in the
  // basin - averages of climate models (GET /weather/climate.json), not the weather of any day.
  var SEASON_NAMES = { winter: "Winter (Dec-Feb)", spring: "Spring", summer: "Summer", autumn: "Autumn", year: "Whole year" };
  var climateBox = null;
  var climateData = null;
  var climateWindow = "2036-2049";

  function signed(value, unit) {
    if (value === null || value === undefined) {
      return "-";
    }
    return (value > 0 ? "+" : value < 0 ? "−" : "±") + Math.abs(value) + unit;
  }

  function climateSection() {
    var details = document.createElement("details");
    details.id = "eddie-climate-2050";
    details.style.marginTop = "6px";
    var summary = document.createElement("summary");
    summary.textContent = "Climate around 2050 (scenario)";
    summary.style.cursor = "pointer";
    summary.style.fontWeight = "600";
    details.appendChild(summary);
    climateBox = document.createElement("div");
    climateBox.style.marginTop = "4px";
    climateBox.textContent = "Open to load.";
    details.appendChild(climateBox);
    details.addEventListener("toggle", function () {
      if (details.open) {
        loadClimate();
      }
    });
    return details;
  }

  function loadClimate() {
    if (climateData && climateData.status === "ready") {
      renderClimate();
      return;
    }
    climateBox.textContent = "Loading the climate scenario…";
    fetch(BACKEND_URL + "/weather/climate.json", { cache: "no-store" })
      .then(function (response) { return response.ok ? response.json() : null; })
      .then(function (data) {
        climateData = data;
        renderClimate();
      })
      .catch(function () {
        climateBox.textContent = "The climate scenario could not be loaded (backend not reachable).";
      });
  }

  // A table cell: a main line and, smaller below it, a second one (the models' range).
  function cell(row, text, head, small) {
    var td = document.createElement(head ? "th" : "td");
    td.textContent = text;
    td.style.padding = "2px 3px";
    td.style.textAlign = head ? "left" : "right";
    td.style.verticalAlign = "top";
    if (small) {
      var sub = document.createElement("div");
      sub.textContent = small;
      sub.style.fontSize = "0.8em";
      sub.style.opacity = "0.75";
      sub.style.fontWeight = "normal";
      td.appendChild(sub);
    }
    row.appendChild(td);
    return td;
  }

  function rangeText(spread, unit) {
    if (!spread || spread.low === null || spread.low === undefined) {
      return "";
    }
    return signed(spread.low, "") + " to " + signed(spread.high, unit);
  }

  function renderClimate() {
    var data = climateData;
    climateBox.textContent = "";
    if (!data || data.status === "not_loaded") {
      climateBox.textContent = "Not loaded yet: the twin fetches the climate models once (a few minutes, " +
        "started when the worker starts and every night at 05:25). Loaded: " + (data ? data.loaded : "?") + ".";
      return;
    }
    var intro = document.createElement("div");
    intro.textContent = "Change from " + data.baseline + ": median of " + data.models.length +
      " climate models, their range below it. Averages over many years for the whole basin, not the weather of any day.";
    climateBox.appendChild(intro);
    var pick = document.createElement("select");
    pick.id = "eddie-climate-window";
    ["2021-2035", "2036-2049"].forEach(function (name) {
      var option = document.createElement("option");
      option.value = name;
      option.textContent = name === "2036-2049" ? "Around 2050 (2036-2049)" : "Soon (2021-2035)";
      pick.appendChild(option);
    });
    pick.value = climateWindow;
    pick.style.margin = "4px 0";
    pick.addEventListener("change", function () {
      climateWindow = pick.value;
      renderClimate();
    });
    climateBox.appendChild(pick);
    var table = document.createElement("table");
    table.style.borderCollapse = "collapse";
    table.style.fontSize = "0.9em";
    table.style.width = "100%";
    var head = document.createElement("tr");
    cell(head, "Season", true, "rain " + data.baseline);
    cell(head, "Rain", true);
    cell(head, "Temp.", true);
    cell(head, "Days ≥ " + data.heavy_mm + " mm", true);
    table.appendChild(head);
    data.seasons.forEach(function (season) {
      var row = document.createElement("tr");
      var ref = season.reference && season.reference.rain_mm;
      cell(row, SEASON_NAMES[season.season] || season.season, true,
           ref && ref.median !== null ? ref.median + " mm" : "");
      var w = (season.windows || []).filter(function (x) { return x.window === climateWindow; })[0];
      if (!w || !w.available) {
        cell(row, "-");
        cell(row, "-");
        cell(row, "-");
      } else {
        cell(row, signed(w.rain_change_pct.median, " %"), false, rangeText(w.rain_change_pct, " %"));
        cell(row, signed(w.temp_change_c.median, " °C"), false, rangeText(w.temp_change_c, " °C"));
        cell(row, signed(w.heavy_days_change.median, ""), false, rangeText(w.heavy_days_change, ""));
      }
      table.appendChild(row);
    });
    climateBox.appendChild(table);
    climateBox.appendChild(decadeChart(data.decades || []));
    var notes = document.createElement("div");
    notes.style.marginTop = "4px";
    notes.textContent = "Scenario: " + data.scenario + ". Point: " + data.point + ". Rain: change of the season's " +
      "total; the models agree on warming far more than on rain - read the range. " +
      (data.status === "partial" ? "Still loading (" + data.loaded + "): numbers may change. " : "") +
      data.attribution + ".";
    climateBox.appendChild(notes);
  }

  // Yearly rain per decade (median of the models, bar; their range, line) and temperature (label).
  function decadeChart(decades) {
    var ns = "http://www.w3.org/2000/svg";
    var width = 300, height = 120, pad = 22;
    var svg = document.createElementNS(ns, "svg");
    svg.setAttribute("viewBox", "0 0 " + width + " " + height);
    svg.setAttribute("width", "100%");
    svg.setAttribute("role", "img");
    svg.setAttribute("aria-label", "Yearly rain and temperature per decade, climate models");
    if (!decades.length) {
      return svg;
    }
    var top = Math.max.apply(null, decades.map(function (d) { return d.rain_mm.high || d.rain_mm.median || 0; })) * 1.05;
    var step = (width - 2 * pad) / decades.length;
    function y(mm) { return height - pad - (mm / top) * (height - 2 * pad); }
    function add(tag, attrs, text) {
      var el = document.createElementNS(ns, tag);
      Object.keys(attrs).forEach(function (k) { el.setAttribute(k, attrs[k]); });
      if (text) {
        el.textContent = text;
      }
      svg.appendChild(el);
      return el;
    }
    add("text", { x: pad, y: 10, "font-size": 9, fill: "currentColor" }, "Rain per year (mm) and mean temperature, per decade");
    decades.forEach(function (d, i) {
      var x = pad + i * step + step * 0.2, w = step * 0.6;
      var future = parseInt(d.decade, 10) >= 2020;
      add("rect", { x: x, y: y(d.rain_mm.median), width: w, height: Math.max(0, height - pad - y(d.rain_mm.median)),
                    fill: future ? "#d08c3c" : "#4a86c5", opacity: 0.8 });
      add("line", { x1: x + w / 2, x2: x + w / 2, y1: y(d.rain_mm.low), y2: y(d.rain_mm.high),
                    stroke: "currentColor", "stroke-width": 1 });
      add("text", { x: x + w / 2, y: height - pad + 10, "font-size": 8, "text-anchor": "middle", fill: "currentColor" }, d.decade);
      add("text", { x: x + w / 2, y: y(d.rain_mm.high) - 3, "font-size": 8, "text-anchor": "middle", fill: "currentColor" },
          d.temp_c.median + "°");
    });
    return svg;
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
    var bridgesBroken = false;
    setInterval(function () {
      attachNote();
      refreshArea(false);
      // The 3D bridges do not depend on the rain layer: on their own, stopped alone after an error.
      if (!bridgesBroken) {
        try {
          tickBridges();
        } catch (error) {
          bridgesBroken = true;
          try {
            removeBridges();
          } catch (e) {
            bridgesBuilt = null;
          }
          setBridgesNote("3D bridges: stopped after an error (" + error.message + ").");
          if (window.console) {
            window.console.error("[eddie-bridges3d]", error);
          }
        }
      }
      if (broken) {
        return;
      }
      try {
        tick();
      } catch (error) {
        // Stopped until the page is reloaded: the rest of the twin goes on without it.
        broken = true;
        try {
          hideAll();
        } catch (e) {
          built = null;
          near = null;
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
    setBridges: setBridgesOn,
    state: function () {
      return {
        enabled: enabled, note: lastNote, drops: built ? built.drops_count : 0,
        cells: built ? built.cells_count : 0, hours: shown,
        near: near ? { shown: !!near.drops.show, mm: near.material.uniforms.blend, thin: near.thin } : null,
        wind: { east: windShown.e, north: windShown.n, text: windShown.text },
        bridges: { on: bridgesOn, note: bridgesNote, drawn: bridgesBuilt ? bridgesBuilt.count : 0 }
      };
    }
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", start);
  } else {
    start();
  }
})();
