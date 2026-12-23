"""yolo layout as a creator: skeleton, validate (rules + hook, each error kind), publish through a pull request."""
import pytest
import yaml

from conftest import write_dataset
from kaos_lib import layouts
from kaos_lib.errors import DatasetError, ValidationFailed

yolo = layouts.load("yolo")
validate = yolo.validate


def skeleton(classes, description=""):
    return yolo.skeleton("dataset-pets", description, {"classes": classes})


def test_skeleton_is_a_valid_layout():
    files = skeleton(["cat", "dog"], "pets")
    data = yaml.safe_load(files["data.yaml"])
    assert data["nc"] == 2 and data["names"] == {0: "cat", 1: "dog"}
    assert (data["train"], data["val"], data["test"]) == ("images/train", "images/val", "images/test")
    for kind in ("images", "labels"):
        for split in ("train", "val", "test"):
            assert f"{kind}/{split}/.keep" in files
    assert "pets" in files["README.md"].decode()


def test_skeleton_data_yaml_text_matches_kaos_lake():
    text = skeleton(["cat", 'do"g'])["data.yaml"].decode()
    assert text == (
        "# YOLO txt dataset. Paths are relative to the dataset's root.\n"
        "path: .\ntrain: images/train\nval: images/val\ntest: images/test\n"
        'nc: 2\nnames:\n  0: "cat"\n  1: "do\\"g"\n')
    assert set(skeleton(["a"])) == {
        "README.md", "data.yaml", *(f"{k}/{s}/.keep" for k in ("images", "labels") for s in ("train", "val", "test"))}


def test_skeleton_with_11_classes_keeps_numeric_order():
    files = skeleton([f"c{i}" for i in range(11)])
    text = files["data.yaml"].decode()
    assert [ln.split(":")[0].strip() for ln in text.splitlines() if ln.startswith("  ")] == [str(i) for i in range(11)]
    assert yaml.safe_load(text)["names"] == {i: f"c{i}" for i in range(11)}


def test_skeleton_needs_classes():
    with pytest.raises(DatasetError, match="Class names needs at least one item"):
        skeleton([" ", ""])


def test_a_skeleton_validates_once_images_and_labels_are_added(tmp_path):
    root = tmp_path / "d"
    for path, content in skeleton(["a", "b"]).items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_bytes(content)
    assert "images/**: no file matches (required)" in validate(root).errors
    write_dataset(root)
    assert validate(root).ok


def test_validate_ok(dataset_dir):
    assert validate(dataset_dir).ok


def test_validate_accepts_list_style_names(dataset_dir):
    (dataset_dir / "data.yaml").write_text(
        "train: images/train\nval: images/val\nnc: 2\nnames: [a, b]\n")
    assert validate(dataset_dir).ok


def _errors(root):
    return "\n".join(validate(root).errors)


def test_validate_missing_data_yaml(tmp_path):
    assert "data.yaml: no file matches (required)" in _errors(tmp_path)


def test_validate_nc_mismatch(dataset_dir):
    text = (dataset_dir / "data.yaml").read_text().replace("nc: 2", "nc: 3")
    (dataset_dir / "data.yaml").write_text(text)
    assert "nc is 3 but names has 2" in _errors(dataset_dir)


def test_validate_image_without_label(tmp_path):
    root = write_dataset(tmp_path / "d", skip_label=("train", "b"))
    assert "images/train/b.jpg has no labels/train/b.txt" in _errors(root)


@pytest.mark.parametrize("line,fragment", [
    ("0 0.5 0.5 0.2", "expected '<class-id> <x> <y> <w> <h>'"),
    ("5 0.5 0.5 0.2 0.2", "class id 5 is outside 0..1"),
    ("0 1.5 0.5 0.2 0.2", "coordinates must be within [0,1]"),
    ("x 0.5 0.5 0.2 0.2", "an integer class id, then numbers: x 0.5 0.5 0.2 0.2"),
    ("0 0.5 abc 0.2 0.2", "an integer class id, then numbers: 0 0.5 abc"),
])
def test_validate_label_line_errors(tmp_path, line, fragment):
    root = write_dataset(tmp_path / "d", bad_label=line)
    assert fragment in _errors(root)


def test_validate_aggregates_all_errors(tmp_path):
    root = write_dataset(tmp_path / "d", bad_label="9 2 2 2 2", skip_label=("val", "a"))
    errors = validate(root).errors
    assert len(errors) >= 3  # class id, coordinates, missing label
    assert "more" not in validate(root).format()


def test_validate_requires_train_and_val_images(tmp_path):
    root = write_dataset(tmp_path / "d")
    for f in (root / "images" / "val").iterdir():
        f.unlink()
    assert "images/val/ has no images" in _errors(root)


def test_a_line_the_rule_refuses_is_reported_once(tmp_path):
    root = write_dataset(tmp_path / "d", bad_label="0 nan 0.5 0.2 0.2")
    assert sum("labels/train/a.txt:1:" in e for e in validate(root).errors) == 1


def test_publish_opens_pull_request_and_never_writes_main(fake, client, dataset_dir):
    result = yolo.publish(dataset_dir, "dataset-default", "add images", client=client)
    assert result.branch.startswith("draft-") and result.pull_id == "1"
    assert result.pull_url == "http://lakefs.test/repositories/dataset-default/pulls/1"
    r = fake.repos["dataset-default"]
    assert r["pulls"][0]["source_branch"] == result.branch and r["pulls"][0]["destination_branch"] == "main"
    assert all(branch != "main" for _, _, branch, _ in fake.writes)       # uploads only on the draft
    assert [b for b, *_ in r["commit_log"]] == [result.branch]            # the only commit is on the draft
    assert fake.tree("dataset-default", "main") == {}                     # main untouched until the PR is merged
    assert "images/train/a.jpg" in fake.tree("dataset-default", result.branch)


def test_publish_creates_missing_repo_with_labels_then_pr(fake, client, dataset_dir):
    result = yolo.publish(dataset_dir, "dataset-new", "first", description="d", client=client)
    assert result.created and result.pull_id
    assert fake.repos["dataset-new"]["metadata"] == {
        "kaos.kind": "dataset", "kaos.template": "yolo", "kaos.description": "d"}
    assert all(branch != "main" for _, _, branch, _ in fake.writes)


def test_publish_invalid_dataset_uploads_nothing(fake, client, tmp_path):
    root = write_dataset(tmp_path / "d", bad_label="0 9 9 9 9")
    with pytest.raises(ValidationFailed) as err:
        yolo.publish(root, "dataset-default", "m", client=client)
    assert err.value.errors and fake.writes == []


def test_publish_is_idempotent_nothing_to_publish(fake, client, dataset_dir):
    first = yolo.publish(dataset_dir, "dataset-default", "one", client=client)
    # merge the draft into main as a PR merge would
    r = fake.repos["dataset-default"]
    r["branches"]["main"]["commit"] = r["branches"][first.branch]["commit"]
    with pytest.raises(DatasetError, match="nothing to publish"):
        yolo.publish(dataset_dir, "dataset-default", "two", client=client)


def test_publish_mirrors_deletions(fake, client, dataset_dir):
    r = fake.repos["dataset-default"]
    r["commits"]["c-old"] = {"images/train/gone.jpg": b"x"}
    r["branches"]["main"]["commit"] = "c-old"
    result = yolo.publish(dataset_dir, "dataset-default", "m", client=client)
    assert "images/train/gone.jpg" not in fake.tree("dataset-default", result.branch)


def test_publish_direct_only_when_asked(fake, client, dataset_dir):
    result = yolo.publish(dataset_dir, "dataset-default", "m", via_pull_request=False, client=client)
    assert result.branch == "main" and result.pull_id is None
    assert "data.yaml" in fake.tree("dataset-default", "main")


def _with_names(root, names_block, nc):
    (root / "data.yaml").write_text(
        f"train: images/train\nval: images/val\nnc: {nc}\nnames:\n{names_block}\n")


def test_validate_names_mapping_with_11_classes_in_numeric_order(dataset_dir):
    _with_names(dataset_dir, "\n".join(f"  {i}: c{i}" for i in range(11)), 11)
    assert validate(dataset_dir).ok


def test_validate_names_ids_must_be_exactly_0_to_nc_minus_1(dataset_dir):
    _with_names(dataset_dir, "  0: a\n  2: b", 2)
    assert "ids must be exactly 0..1" in _errors(dataset_dir)


def test_validate_names_keys_must_be_integers(dataset_dir):
    _with_names(dataset_dir, '  "0": a\n  b: b', 2)
    assert "keys must be integer class ids" in _errors(dataset_dir)


# ---- pose / segmentation / optional nc
def _pose_dataset(root, label, kpt="[3, 3]", extra=""):
    write_dataset(root)
    (root / "data.yaml").write_text(
        f"train: images/train\nval: images/val\nnames:\n  0: person\nkpt_shape: {kpt}\n{extra}")
    for split in ("train", "val"):
        for stem in ("a", "b"):
            (root / "labels" / split / f"{stem}.txt").write_text(label + "\n")
    return root


GOOD_POSE_D3 = "0 0.5 0.5 0.2 0.2 0.1 0.1 2 0.2 0.2 1 0.3 0.3 0"      # 5 + 3*3 values


def test_validate_pose_with_visibility_ok(tmp_path):
    assert validate(_pose_dataset(tmp_path / "p", GOOD_POSE_D3)).ok


def test_validate_pose_d2_ok(tmp_path):
    assert validate(_pose_dataset(tmp_path / "p", "0 0.5 0.5 0.2 0.2 0.1 0.1 0.2 0.2 0.3 0.3", "[3, 2]")).ok


@pytest.mark.parametrize("label,fragment", [
    ("0 0.5 0.5 0.2 0.2 0.1 0.1 2", "3 keypoints x 3 values (14 values), got 8"),       # too few
    ("0 0.5 0.5 0.2 0.2 0.1 0.1 3 0.2 0.2 1 0.3 0.3 0", "visibility must be 0, 1 or 2"),
    ("0 0.5 0.5 0.2 0.2 1.1 0.1 2 0.2 0.2 1 0.3 0.3 0", "coordinates must be within [0,1]"),
    ("0 0.5 0.5 0.2 0.2 0.1 0.1 2 0.2 0.2 1 0.3 -0.3 0", "coordinates must be within [0,1]"),
    ("4 0.5 0.5 0.2 0.2 0.1 0.1 2 0.2 0.2 1 0.3 0.3 0", "class id 4 is outside"),
])
def test_validate_pose_label_errors(tmp_path, label, fragment):
    assert fragment in _errors(_pose_dataset(tmp_path / "p", label))


@pytest.mark.parametrize("kpt,fragment", [
    ("[3]", "data.yaml: kpt_shape: needs at least 2 items"),
    ("[0, 3]", "data.yaml: kpt_shape[0]: must be at least 1"),
    ("[3, 4]", "data.yaml: kpt_shape [K, D] needs D 2 or 3 (got 4)"),
    ("oops", "data.yaml: kpt_shape: must be array"),
    ("[3.5, 3]", "data.yaml: kpt_shape[0]: must be integer"),
])
def test_validate_bad_kpt_shape(tmp_path, kpt, fragment):
    assert fragment in _errors(_pose_dataset(tmp_path / "p", GOOD_POSE_D3, kpt))


def test_validate_segmentation_polygons_ok_and_mixed_with_boxes(tmp_path):
    root = write_dataset(tmp_path / "s")
    (root / "labels" / "train" / "a.txt").write_text("0 0.1 0.1 0.9 0.1 0.5 0.9\n1 0.5 0.5 0.2 0.2\n")
    assert validate(root).ok


@pytest.mark.parametrize("line", ["0 0.1 0.1 0.9 0.1 0.5", "0 0.1 0.1", "0 0.1 0.1 0.9 0.1 0.5 0.9 0.4"])
def test_validate_segmentation_needs_even_coordinate_count_at_least_6(tmp_path, line):
    root = write_dataset(tmp_path / "s", bad_label=line)
    assert "segmentation" in _errors(root)


def test_validate_segmentation_coordinates_in_range(tmp_path):
    root = write_dataset(tmp_path / "s", bad_label="0 0.1 0.1 0.9 1.5 0.5 0.9")
    assert "coordinates must be within [0,1]" in _errors(root)


def test_validate_nc_is_optional_when_names_given(dataset_dir):
    (dataset_dir / "data.yaml").write_text("train: images/train\nval: images/val\nnames:\n  0: a\n  1: b\n")
    assert validate(dataset_dir).ok
    (dataset_dir / "labels" / "train" / "a.txt").write_text("2 0.5 0.5 0.2 0.2\n")   # id derived from names
    assert "class id 2 is outside 0..1" in _errors(dataset_dir)


def test_validate_names_required(dataset_dir):
    (dataset_dir / "data.yaml").write_text("train: images/train\nval: images/val\nnc: 2\n")
    assert "data.yaml: (root): names is required" in _errors(dataset_dir)


def test_validate_nc_checked_against_names_only_when_both_present(dataset_dir):
    (dataset_dir / "data.yaml").write_text("train: images/train\nval: images/val\nnc: 5\nnames: [a, b]\n")
    assert "nc is 5 but names has 2" in _errors(dataset_dir)


def test_publish_pose_dataset_through_pr(fake, client, tmp_path):
    root = _pose_dataset(tmp_path / "p", GOOD_POSE_D3)
    assert yolo.publish(root, "dataset-default", "pose", client=client).pull_id


def test_publish_no_validate_uploads_an_invalid_dataset(fake, client, tmp_path):
    root = write_dataset(tmp_path / "d", bad_label="0 9 9 9 9")
    assert yolo.publish(root, "dataset-default", "m", validate_first=False, client=client).pull_id


def test_publish_records_metadata_on_the_commit(fake, client, dataset_dir):
    result = yolo.publish(dataset_dir, "dataset-default", "m", metadata={"source": "labeler", "n": 3}, client=client)
    log = fake.repos["dataset-default"]["commit_log"]
    meta = dict(log[-1][3])
    assert meta.pop("kaos.files").isdigit() and meta.pop("kaos.bytes").isdigit()   # the upload's totals
    assert log[-1][0] == result.branch and meta == {"source": "labeler", "n": "3"}
