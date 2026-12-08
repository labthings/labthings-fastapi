"""Test the numpy types.

This module tests the new model and annotated type for numpy arrays.
It's intended that the old tests (`../test_numpy_type.py`) will be
removed once the old types are retired.
"""

import base64
from datetime import datetime
from typing import Annotated, TypeAlias

import numpy as np
import pytest
from pydantic import RootModel, ValidationError

import labthings_fastapi as lt
from labthings_fastapi.types.numpy import Base64NDArrayModel, NDArrayAnnotation

NDArray: TypeAlias = Annotated[np.ndarray, NDArrayAnnotation]


class NumpyThing(lt.Thing):
    """A Thing with arrays used in properties and actions.

    This is tested in `test_property` and `test_action`"""

    prop: NDArray = lt.property(default_factory=lambda: np.zeros((10,)))

    @lt.action
    def echo(self, input: NDArray) -> NDArray:
        return input


@pytest.fixture
def server():
    return lt.ThingServer.from_things({"thing": NumpyThing})


@pytest.fixture
def client(server):
    with server.test_client() as tc:
        yield lt.ThingClient.from_url("/thing/", client=tc)


@pytest.fixture
def thing(server):
    thing = server.things["thing"]
    assert isinstance(thing, NumpyThing)
    return thing


ARRAYS = (
    [  # Unsigned integer types
        np.arange(0, 255, dtype=d) for d in [np.uint8, np.uint16, np.uint32, np.uint64]
    ]
    + [  # Signed integer types
        np.arange(-100, 100, dtype=d) for d in [np.int8, np.int16, np.int32, np.int64]
    ]
    + [  # Floating point types
        3 ** np.arange(-5, 5, dtype=d)
        for d in [np.float16, np.float32, np.float64, np.float128]
    ]
    + [  # Complex types
        np.array([0.4 + 0.7j, 35 + 85j, 89, -49j], dtype=d)
        for d in [np.complex64, np.complex128, np.complex256]
    ]
    + [  # Boolean arrays
        np.array([False, True, False, True], dtype=np.bool)
    ]
    + [  # Scalars
        np.array(1000),  # scalar int
        np.array(10.0),  # scalar float
    ]
    + [  # Non-numeric float values
        np.array([0.0, 1.0, np.inf, -np.inf, np.nan])
    ]
    + [  # Both little- and big-endian arrays
        np.array([0, -4, 16, 255], dtype=d) for d in ["<i2", ">i2", "<i8", ">i8"]
    ]
)


UNSUPPORTED_ARRAYS = [
    # Record arrays aren't supported
    np.array([(1.0, 2), (3.0, 4)], dtype=[("x", "<f8"), ("y", "<i8")]),
    # Object arrays aren't supported
    np.array([None, object()]),
    # Datetime and timedelta aren't supported
    np.array([datetime.now()]),
    np.array([datetime.now() - datetime.fromtimestamp(0)]),
    # Strings aren't supported
    np.array(["an", "array", "of", "strings"]),
    # Bytes aren't supported
    np.array(b"01234"),
    # A record array with one record might confuse things
    np.array([1.0, 2.0], dtype=[("name", "<f8")]),
]


FIELDS = {
    "element_type",
    "element_length",
    "byte_order",
    "shape",
    "array_order",
    "data",
}


class NDArrayRootModel(RootModel):
    root: Annotated[np.ndarray, NDArrayAnnotation]


@pytest.mark.parametrize("array", ARRAYS)
def test_array_roundtrip_json(array):
    """Check an array can be serialised and reconstructed from JSON."""
    model = Base64NDArrayModel.from_array(array)
    json = model.model_dump_json()
    reconstructed = Base64NDArrayModel.model_validate_json(json)
    reconstructed_array = reconstructed.to_array()
    assert array.dtype == reconstructed_array.dtype
    assert array.dtype.descr == reconstructed_array.dtype.descr
    assert np.array_equal(array, reconstructed_array, equal_nan=True)


@pytest.mark.parametrize("array", ARRAYS)
def test_array_roundtrip_python(array):
    """Check an array can be serialised and reconstructed from Python."""
    model = Base64NDArrayModel.from_array(array)
    json = model.model_dump()
    reconstructed = Base64NDArrayModel.model_validate(json)
    reconstructed_array = reconstructed.to_array()
    assert array.dtype == reconstructed_array.dtype
    assert array.dtype.descr == reconstructed_array.dtype.descr
    assert np.array_equal(array, reconstructed_array, equal_nan=True)


@pytest.mark.parametrize("array", UNSUPPORTED_ARRAYS)
def test_array_unsupported(array):
    """Check unsupported arrays give a good exception."""
    with pytest.raises(ValueError, match="not supported"):
        Base64NDArrayModel.from_array(array)


@pytest.mark.parametrize(
    ("input", "msg"),
    [
        (  # Booleans must be 1 byte long
            {
                "element_type": "bool",
                "element_length": 2,
                "byte_order": "little",
                "array_order": "c-contiguous",
                "shape": (1,),
                "data": b"",
            },
            "unsupported_length",
        ),
        (  # Ints >1 byte must have byte_order
            {
                "element_type": "int",
                "element_length": 2,
                "array_order": "c-contiguous",
                "shape": (1,),
                "data": b"",
            },
            "byte_order",
        ),
        (  # 3 byte ints are not a thing!
            {
                "element_type": "int",
                "element_length": 3,
                "byte_order": "little",
                "array_order": "c-contiguous",
                "shape": (1,),
                "data": b"",
            },
            "unsupported_length",
        ),
        (  # Mismatched length
            {
                "element_type": "uint",
                "element_length": 1,
                "byte_order": "little",
                "array_order": "c-contiguous",
                "shape": (3,),
                "data": base64.b64encode(b"0000"),
            },
            "length_mismatch",
        ),
    ],
)
def test_invalid_json(input, msg):
    """Test invalid input fails at validation stage, not afterwards."""
    with pytest.raises(ValidationError, match=msg):
        Base64NDArrayModel.model_validate(input)


def test_descr_mismatch():
    """Check the error that occurs when `dtype.descr` doesn't match.

    This is an error I don't ever expect in reality. We already check
    the relevant properties of an array's datatype, and raise an
    error if it's not supported (see previous test).

    As a belt-and-braces check, we generate the `numpy.dtype.descr`
    value we'd expect given the datatype, element size, and endianness
    that we have recorded, and check our array has the expected
    value.

    This `numpy`-specific string is what gets recorded in a ``npz`` file
    to allow the data to be reinflated, so it's a very good check that
    we have correctly recorded the array's parameters.

    Any array that's not properly supported will fail before we check
    ``descr`` so this test mocks the property to trigger the error.
    """

    class ArrayModelWithBrokenDescr(Base64NDArrayModel):
        """This feels simpler and clearer than mocking the class."""

        @property
        def _descr(self) -> list[tuple[str, str]]:
            return [("", "!!!")]

    with pytest.raises(ValueError, match="dtype.descr"):
        ArrayModelWithBrokenDescr.from_array(np.array([1, 2, 3]))


@pytest.mark.parametrize("array", ARRAYS)
def test_rootmodel_annotation(array):
    """Test that the annotated type validates and serialises correctly in Python."""
    model = NDArrayRootModel(array)
    dumped = model.model_dump()
    assert set(dumped.keys()) == FIELDS
    reconstructed = NDArrayRootModel.model_validate(dumped)
    reconstructed_array = reconstructed.root
    assert array.dtype == reconstructed_array.dtype
    assert array.dtype.descr == reconstructed_array.dtype.descr
    assert np.array_equal(array, reconstructed_array, equal_nan=True)


@pytest.mark.parametrize("array", ARRAYS)
def test_rootmodel_annotation_json(array):
    """Test that the annotated type validates and serialises correctly in JSON."""
    model = NDArrayRootModel(array)
    dumped = model.model_dump_json()
    for field in FIELDS:
        assert field in dumped
    reconstructed = NDArrayRootModel.model_validate_json(dumped)
    reconstructed_array = reconstructed.root
    assert array.dtype == reconstructed_array.dtype
    assert array.dtype.descr == reconstructed_array.dtype.descr
    assert np.array_equal(array, reconstructed_array, equal_nan=True)


def test_annotation_jsonschema():
    """Make sure the JSON Schema is as expected."""
    schema = NDArrayRootModel.model_json_schema()
    assert schema["title"] == "Numeric Array"  # customised by the annotation
    assert schema["properties"]["element_type"]["description"] == (
        # Check that docstrings are correctly pulled through as descriptions
        "The datatype of each array element."
    )
    assert set(schema["properties"]["element_type"]["enum"]) == {
        # Check the datatype options match what's expected
        "bool",
        "int",
        "uint",
        "float",
        "complex",
    }
    assert schema["properties"]["element_length"]["type"] == "integer"
    assert set(schema["properties"]["byte_order"]["enum"]) == {"little", "big", None}
    # We only support c-contiguous arrays. Check that's clear.
    assert schema["properties"]["array_order"]["const"] == "c-contiguous"
    assert schema["properties"]["shape"]["type"] == "array"
    assert schema["properties"]["shape"]["items"] == {"type": "integer"}
    assert schema["properties"]["data"]["format"] == "base64"
    for v in schema["properties"].values():
        assert len(v["description"]) > 0, "All properties should have a description."


@pytest.mark.parametrize("array", ARRAYS)
def test_property(array, thing, client):
    """Check we can use a property typed as an array."""
    # Check the default value on client and server
    assert (thing.prop == np.zeros((10,))).all()  # Check the default value
    val = client.prop
    model = Base64NDArrayModel.model_validate(val)
    retrieved = model.to_array()
    assert np.array_equal(retrieved, thing.prop, equal_nan=True)

    # Set it on the server and check it from the client
    thing.prop = array
    val = client.prop
    model = Base64NDArrayModel.model_validate(val)
    retrieved = model.to_array()
    assert np.array_equal(retrieved, array, equal_nan=True)

    # Reset the server
    thing.prop = np.zeros((10,))

    # Set it on the client and check the server
    client.prop = Base64NDArrayModel.from_array(array).model_dump(mode="json")
    assert np.array_equal(array, thing.prop, equal_nan=True)


@pytest.mark.parametrize("array", ARRAYS)
def test_action(array, thing, client):
    """Check we can use arrays as input/output."""
    # Use the model to construct something that will validate as an array
    input = Base64NDArrayModel.from_array(array).model_dump(mode="json")
    # Send it to the server - we should get back the same array
    output = client.echo(input=input)
    # Validate it and turn it back into an array
    model = Base64NDArrayModel.model_validate(output)
    retrieved = model.to_array()
    # Check it survived the round trip
    assert np.array_equal(retrieved, array, equal_nan=True)
