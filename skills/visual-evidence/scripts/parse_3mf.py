#!/usr/bin/env python3
"""Read 3MF mesh data for the visual-evidence renderer."""

import json
import sys
import zipfile
import xml.etree.ElementTree as ET


def tag(element):
    return element.tag.rsplit("}", 1)[-1]


def children(element, name):
    return [child for child in element if tag(child) == name]


def resolve_model(archive):
    try:
        rels = ET.fromstring(archive.read("_rels/.rels"))
        for rel in rels:
            if rel.attrib.get("Type", "").endswith("/3dmodel"):
                target = rel.attrib["Target"].lstrip("/")
                if target in archive.namelist():
                    return target
    except (KeyError, ET.ParseError):
        pass
    if "3D/3dmodel.model" in archive.namelist():
        return "3D/3dmodel.model"
    raise ValueError("package has no 3D model")


def parse_color(value):
    value = value.strip()
    if len(value) not in (7, 9) or not value.startswith("#"):
        raise ValueError(f"invalid 3MF colour {value!r}")
    if len(value) == 9:
        value = value[:7]
    int(value[1:], 16)
    return value.upper()


def colors_from_resources(resources):
    colors = {}
    for group in resources:
        group_id = group.attrib.get("id")
        if group_id is None:
            continue
        if tag(group) == "basematerials":
            values = [parse_color(item.attrib["displaycolor"]) for item in children(group, "base")]
        elif tag(group) == "colorgroup":
            values = [parse_color(item.attrib["color"]) for item in children(group, "color")]
        else:
            continue
        colors[group_id] = values
    return colors


def transform_of(text):
    if not text:
        return (1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0)
    values = tuple(float(value) for value in text.split())
    if len(values) != 12:
        raise ValueError("component transform must have 12 values")
    return values


def transform_point(point, transform):
    x, y, z = point
    a, b, c, d, e, f, g, h, i, j, k, l = transform
    return (a * x + b * y + c * z + j,
            d * x + e * y + f * z + k,
            g * x + h * y + i * z + l)


def compose(parent, local):
    rows = (parent[:3], parent[3:6], parent[6:9])
    cols = ((local[0], local[3], local[6]),
            (local[1], local[4], local[7]),
            (local[2], local[5], local[8]))
    linear = tuple(sum(rows[r][k] * cols[c][k] for k in range(3))
                   for r in range(3) for c in range(3))
    offset = transform_point((local[9], local[10], local[11]), parent)
    return (linear[0], linear[1], linear[2], linear[3], linear[4], linear[5],
            linear[6], linear[7], linear[8], *offset)


def fallback_color(object_id):
    hues = ("#D85C63", "#3989B8", "#4C9A69", "#AB70B8", "#D28B37", "#3A9A9A")
    return hues[(int(object_id) - 1) % len(hues)]


def parse_model(data):
    root = ET.fromstring(data)
    resources = next((item for item in root if tag(item) == "resources"), None)
    build = next((item for item in root if tag(item) == "build"), None)
    if resources is None or build is None:
        raise ValueError("model needs resources and a build section")
    materials = colors_from_resources(list(resources))
    objects = {item.attrib["id"]: item for item in children(resources, "object")}
    triangles = []

    def visit(object_id, parent, inherited_color, stack):
        if object_id in stack:
            raise ValueError("component cycle in model")
        item = objects.get(object_id)
        if item is None:
            raise ValueError(f"component refers to missing object {object_id}")
        own_pid = item.attrib.get("pid")
        own_index = item.attrib.get("pindex")
        default_color = inherited_color or fallback_color(object_id)
        if own_pid in materials and own_index is not None:
            try:
                default_color = materials[own_pid][int(own_index)]
            except (IndexError, ValueError):
                raise ValueError("object has invalid material index") from None
        mesh = next((part for part in item if tag(part) == "mesh"), None)
        if mesh is not None:
            vertex_list = next((part for part in mesh if tag(part) == "vertices"), None)
            triangle_list = next((part for part in mesh if tag(part) == "triangles"), None)
            vertices = [
                tuple(float(vertex.attrib[key]) for key in ("x", "y", "z"))
                for vertex in children(vertex_list, "vertex")
            ] if vertex_list is not None else []
            for tri in children(triangle_list, "triangle") if triangle_list is not None else []:
                try:
                    indices = [int(tri.attrib[key]) for key in ("v1", "v2", "v3")]
                    points = [transform_point(vertices[index], parent) for index in indices]
                except (KeyError, IndexError, ValueError):
                    raise ValueError("mesh triangle has invalid vertex indices") from None
                pid = tri.attrib.get("pid", own_pid)
                property_indices = [
                    tri.attrib.get("p1", own_index),
                    tri.attrib.get("p2", tri.attrib.get("p1", own_index)),
                    tri.attrib.get("p3", tri.attrib.get("p1", own_index)),
                ]
                colors = []
                for prop in property_indices:
                    color = default_color
                    if pid in materials and prop is not None:
                        try:
                            color = materials[pid][int(prop)]
                        except (IndexError, ValueError):
                            raise ValueError("triangle has invalid material index") from None
                    colors.append(color)
                triangles.append({"vertices": points, "colors": colors})
        components = next((part for part in item if tag(part) == "components"), None)
        if components is not None:
            for component in children(components, "component"):
                child_transform = transform_of(component.attrib.get("transform"))
                visit(component.attrib.get("objectid"), compose(parent, child_transform),
                      default_color, stack | {object_id})

    identity = transform_of(None)
    for entry in children(build, "item"):
        object_id = entry.attrib.get("objectid")
        transform = transform_of(entry.attrib.get("transform"))
        visit(object_id, compose(identity, transform), None, set())
    if not triangles:
        raise ValueError("model has no triangles")
    return triangles


def main(path):
    try:
        with zipfile.ZipFile(path) as archive:
            model = resolve_model(archive)
            result = parse_model(archive.read(model))
        print(json.dumps(result, separators=(",", ":")))
    except (OSError, zipfile.BadZipFile, KeyError, ET.ParseError, ValueError) as exc:
        print(f"parse_3mf: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print("usage: parse_3mf.py FILE.3mf", file=sys.stderr)
        raise SystemExit(2)
    raise SystemExit(main(sys.argv[1]))
