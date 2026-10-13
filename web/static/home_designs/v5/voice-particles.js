/* Optional GPU painter for the private voice preview. Simulation stays in the controller. */
(() => {
  'use strict';
  const ATTRIBUTES = { position: 0, shape: 1, color: 2, light: 3 };
  const CONTEXT_OPTIONS = {
    alpha: true, premultipliedAlpha: true, antialias: false,
    depth: false, stencil: false, preserveDrawingBuffer: false,
    desynchronized: true, powerPreference: 'high-performance',
  };

  function shaderSources(webgl2) {
    const vertex = `${webgl2 ? '#version 300 es\n' : ''}
precision highp float;
${webgl2 ? 'in' : 'attribute'} vec2 a_position;
${webgl2 ? 'in' : 'attribute'} vec3 a_shape;
${webgl2 ? 'in' : 'attribute'} vec3 a_color;
${webgl2 ? 'in' : 'attribute'} float a_light;
uniform float u_size;
uniform vec2 u_emblem;
uniform float u_scale;
uniform float u_pixelRatio;
uniform vec3 u_pulse;
uniform float u_highlight;
uniform vec3 u_highlightColor;
${webgl2 ? 'out' : 'varying'} vec4 v_color;
${webgl2 ? 'out' : 'varying'} float v_radius;
${webgl2 ? 'out' : 'varying'} float v_extent;
void main() {
  vec2 pixel = (vec2(u_size) - u_emblem * u_scale) * 0.5 + a_position * u_scale;
  vec2 clip = pixel / u_size * 2.0 - 1.0;
  gl_Position = vec4(clip.x, -clip.y, 0.0, 1.0);
  float radius;
  if (u_highlight > 0.5) {
    if (a_light < 0.025) {
      gl_Position = vec4(2.0, 2.0, 0.0, 1.0);
      gl_PointSize = 1.0;
      v_radius = 0.0; v_extent = 1.0; v_color = vec4(0.0);
      return;
    }
    radius = a_shape.x * (1.08 + a_light * 0.12);
    v_color = vec4(u_highlightColor, a_light * 0.85);
  } else {
    radius = a_shape.x * (1.0 + (u_pulse.x * a_shape.z + u_pulse.y * a_shape.y) * 0.12 + u_pulse.z * 0.1);
    v_color = vec4(a_color, 0.95);
  }
  v_radius = max(0.0, radius * u_scale * u_pixelRatio);
  // One physical pixel outside the mathematical radius lets edge coverage fade
  // without enlarging the circle or clipping its antialiasing at the sprite edge.
  v_extent = v_radius + 1.0;
  gl_PointSize = v_extent * 2.0;
}`;
    const fragment = `${webgl2 ? '#version 300 es\n' : ''}
precision mediump float;
${webgl2 ? 'in' : 'varying'} vec4 v_color;
${webgl2 ? 'in' : 'varying'} float v_radius;
${webgl2 ? 'in' : 'varying'} float v_extent;
${webgl2 ? 'out vec4 outputColor;' : ''}
void main() {
  float distanceFromCenter = length((gl_PointCoord - 0.5) * (v_extent * 2.0));
  float coverage = 1.0 - smoothstep(v_radius - 0.5, v_radius + 0.5, distanceFromCenter);
  float alpha = v_color.a * coverage;
  if (alpha <= 0.0) discard;
  ${webgl2 ? 'outputColor' : 'gl_FragColor'} = vec4(v_color.rgb * alpha, alpha);
}`;
    return { vertex, fragment };
  }

  class ParticlePainter {
    constructor(canvas, gl, webgl2) {
      this.canvas = canvas;
      this.gl = gl;
      this.webgl2 = webgl2;
      this.disposed = false;
      this.lost = false;
      this.failed = false;
      this.capacity = 0;
      this.count = 0;
      this.particles = null;
      this.onLost = event => {
        event.preventDefault();
        this.lost = true;
        this.program = this.staticBuffer = this.dynamicBuffer = null;
      };
      this.onRestored = () => {
        if (this.disposed) return;
        this.lost = false;
        try {
          this.rebuild();
          // The next draw uploads all immutable attributes to the new buffers.
          this.particles = null;
          this.failed = false;
        } catch (_) { this.failed = true; }
      };
      this.rebuild();
      canvas.addEventListener('webglcontextlost', this.onLost);
      canvas.addEventListener('webglcontextrestored', this.onRestored);
    }

    rebuild() {
      const gl = this.gl;
      const source = shaderSources(this.webgl2);
      let vertex = null, fragment = null, program = null;
      try {
        const compile = (type, text) => {
          const shader = gl.createShader(type);
          if (!shader) throw new Error('shader unavailable');
          gl.shaderSource(shader, text);
          gl.compileShader(shader);
          if (!gl.getShaderParameter(shader, gl.COMPILE_STATUS)) {
            gl.deleteShader(shader);
            throw new Error('shader unavailable');
          }
          return shader;
        };
        vertex = compile(gl.VERTEX_SHADER, source.vertex);
        fragment = compile(gl.FRAGMENT_SHADER, source.fragment);
        program = gl.createProgram();
        if (!program) throw new Error('program unavailable');
        gl.attachShader(program, vertex);
        gl.attachShader(program, fragment);
        gl.bindAttribLocation(program, ATTRIBUTES.position, 'a_position');
        gl.bindAttribLocation(program, ATTRIBUTES.shape, 'a_shape');
        gl.bindAttribLocation(program, ATTRIBUTES.color, 'a_color');
        gl.bindAttribLocation(program, ATTRIBUTES.light, 'a_light');
        gl.linkProgram(program);
        if (!gl.getProgramParameter(program, gl.LINK_STATUS)) throw new Error('program unavailable');
        this.program = program;
        this.staticBuffer = gl.createBuffer();
        this.dynamicBuffer = gl.createBuffer();
        if (!this.staticBuffer || !this.dynamicBuffer) throw new Error('buffer unavailable');
        this.uniforms = {};
        for (const name of ['size', 'emblem', 'scale', 'pixelRatio', 'pulse', 'highlight', 'highlightColor']) {
          this.uniforms[name] = gl.getUniformLocation(program, `u_${name}`);
        }
        gl.useProgram(program);
        gl.disable(gl.DEPTH_TEST);
        gl.disable(gl.STENCIL_TEST);
        gl.disable(gl.CULL_FACE);
        gl.enable(gl.BLEND);
        gl.blendEquation(gl.FUNC_ADD);
        gl.blendFunc(gl.ONE, gl.ONE_MINUS_SRC_ALPHA);
        gl.clearColor(0, 0, 0, 0);
      } catch (error) {
        if (program) gl.deleteProgram(program);
        if (this.staticBuffer) gl.deleteBuffer(this.staticBuffer);
        if (this.dynamicBuffer) gl.deleteBuffer(this.dynamicBuffer);
        this.program = this.staticBuffer = this.dynamicBuffer = null;
        throw error;
      } finally {
        if (vertex) gl.deleteShader(vertex);
        if (fragment) gl.deleteShader(fragment);
      }
    }

    bindParticles(particles) {
      const gl = this.gl;
      const count = particles.length;
      if (count > this.capacity) {
        this.capacity = Math.max(64, 2 ** Math.ceil(Math.log2(count)));
        this.staticData = new Float32Array(this.capacity * 6);
        this.dynamicData = new Float32Array(this.capacity * 3);
      }
      // Views change only when a different particle array/count is supplied.
      this.staticView = this.staticData ? this.staticData.subarray(0, count * 6) : new Float32Array(0);
      this.dynamicView = this.dynamicData ? this.dynamicData.subarray(0, count * 3) : new Float32Array(0);
      for (let index = 0, offset = 0; index < count; index++, offset += 6) {
        const point = particles[index];
        this.staticView[offset] = point.radius;
        this.staticView[offset + 1] = point.phaseSin;
        this.staticView[offset + 2] = point.phaseCos;
        this.staticView[offset + 3] = point.red / 255;
        this.staticView[offset + 4] = point.green / 255;
        this.staticView[offset + 5] = point.blue / 255;
      }
      gl.bindBuffer(gl.ARRAY_BUFFER, this.staticBuffer);
      gl.bufferData(gl.ARRAY_BUFFER, this.staticView, gl.STATIC_DRAW);
      gl.enableVertexAttribArray(ATTRIBUTES.shape);
      gl.vertexAttribPointer(ATTRIBUTES.shape, 3, gl.FLOAT, false, 24, 0);
      gl.enableVertexAttribArray(ATTRIBUTES.color);
      gl.vertexAttribPointer(ATTRIBUTES.color, 3, gl.FLOAT, false, 24, 12);
      gl.bindBuffer(gl.ARRAY_BUFFER, this.dynamicBuffer);
      gl.bufferData(gl.ARRAY_BUFFER, this.dynamicView.byteLength, gl.DYNAMIC_DRAW);
      gl.enableVertexAttribArray(ATTRIBUTES.position);
      gl.vertexAttribPointer(ATTRIBUTES.position, 2, gl.FLOAT, false, 12, 0);
      gl.enableVertexAttribArray(ATTRIBUTES.light);
      gl.vertexAttribPointer(ATTRIBUTES.light, 1, gl.FLOAT, false, 12, 8);
      this.particles = particles;
      this.count = count;
    }

    draw(frame) {
      if (this.isLost()) return false;
      if (!frame || !Array.isArray(frame.particles) || !Number.isFinite(frame.size) || frame.size <= 0
          || !Number.isFinite(frame.pixelRatio) || frame.pixelRatio <= 0
          || !Number.isFinite(frame.scale) || frame.scale <= 0
          || !Number.isFinite(frame.emblemWidth) || !Number.isFinite(frame.emblemHeight)) return false;
      const gl = this.gl;
      try {
        if (this.particles !== frame.particles || this.count !== frame.particles.length) this.bindParticles(frame.particles);
        let highlights = false;
        for (let index = 0, offset = 0; index < this.count; index++, offset += 3) {
          const point = frame.particles[index];
          const light = point.cell?.light || 0;
          this.dynamicView[offset] = point.x;
          this.dynamicView[offset + 1] = point.y;
          this.dynamicView[offset + 2] = light;
          if (light >= .025) highlights = true;
        }
        gl.viewport(0, 0, this.canvas.width, this.canvas.height);
        gl.clear(gl.COLOR_BUFFER_BIT);
        gl.useProgram(this.program);
        gl.bindBuffer(gl.ARRAY_BUFFER, this.dynamicBuffer);
        gl.bufferSubData(gl.ARRAY_BUFFER, 0, this.dynamicView);
        const u = this.uniforms;
        gl.uniform1f(u.size, frame.size);
        gl.uniform2f(u.emblem, frame.emblemWidth, frame.emblemHeight);
        gl.uniform1f(u.scale, frame.scale);
        gl.uniform1f(u.pixelRatio, frame.pixelRatio);
        gl.uniform3f(u.pulse, frame.sinPulse, frame.cosPulse, frame.response);
        gl.uniform1f(u.highlight, 0);
        gl.drawArrays(gl.POINTS, 0, this.count);
        if (highlights) {
          gl.uniform1f(u.highlight, 1);
          if (frame.lightTheme) gl.uniform3f(u.highlightColor, 153 / 255, 83 / 255, 64 / 255);
          else gl.uniform3f(u.highlightColor, 1, 230 / 255, 209 / 255);
          gl.drawArrays(gl.POINTS, 0, this.count);
        }
        return true;
      } catch (_) {
        this.failed = true;
        return false;
      }
    }

    isLost() { return this.disposed || this.lost || this.failed || this.gl.isContextLost(); }

    dispose() {
      if (this.disposed) return;
      this.disposed = true;
      this.canvas.removeEventListener('webglcontextlost', this.onLost);
      this.canvas.removeEventListener('webglcontextrestored', this.onRestored);
      if (!this.gl.isContextLost()) {
        if (this.program) this.gl.deleteProgram(this.program);
        if (this.staticBuffer) this.gl.deleteBuffer(this.staticBuffer);
        if (this.dynamicBuffer) this.gl.deleteBuffer(this.dynamicBuffer);
      }
      this.program = this.staticBuffer = this.dynamicBuffer = null;
      this.particles = this.staticData = this.dynamicData = this.staticView = this.dynamicView = null;
      this.count = this.capacity = 0;
    }
  }

  window.CharmParticlePainter = Object.freeze({
    // A successful WebGL acquisition owns this canvas. If initialization later
    // fails, callers must use a fresh canvas for a Canvas2D fallback.
    create(canvas) {
      if (!canvas || typeof canvas.getContext !== 'function') return null;
      try {
        let gl = canvas.getContext('webgl2', CONTEXT_OPTIONS);
        const webgl2 = Boolean(gl);
        if (!gl) gl = canvas.getContext('webgl', CONTEXT_OPTIONS) || canvas.getContext('experimental-webgl', CONTEXT_OPTIONS);
        if (!gl || gl.isContextLost() || gl.getParameter(gl.ALIASED_POINT_SIZE_RANGE)[1] < 4) return null;
        return new ParticlePainter(canvas, gl, webgl2);
      } catch (_) { return null; }
    },
  });
})();
